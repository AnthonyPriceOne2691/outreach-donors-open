"""Оплаченная выдача, которая не пришла за окно опроса, — у сбора продаж (`segment_serp`).

Источник — настоящий адаптер DataForSEO поверх подставного транспорта (`tests/test_serp_dataforseo.py`):
постановка, опрос, номера задач и цена в ответе забора — как у провайдера. Проход, не дождавшийся
части ключей, встаёт до повтора, а не закрывает покупку без них; повтор забирает их по номерам
задач — второй раз не покупает и цену второй раз не пишет. Ждём не дольше `LATE_WAIT`.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from backend.features.core.models.ops import UsageRecordModel
from backend.features.runs.reasons import explained
from backend.features.sales import segment_serp
from backend.features.sales.plan_failures import Kind, of_stop
from backend.features.sales.segment_jobs import RETRIES_SPENT, stop_words
from backend.features.sales.segment_models import SalesSegmentCandidateModel
from backend.features.serp.dataforseo import DataForSeoProvider
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from tests.test_sales_segment_run import hypothesis, make_run
from tests.test_serp_dataforseo import TASK_COST, Provider, _organic, _provider

pytestmark = pytest.mark.asyncio

FIRST, SECOND = "купить велосипед алматы", "велосипеды астана магазин"
RESULTS = {
    FIRST: [_organic(1, "https://velo-one-sample.kz/")],
    SECOND: [_organic(1, "https://velo-two-sample.kz/")],
}


@pytest.fixture(autouse=True)
def quick_polls(monkeypatch: pytest.MonkeyPatch) -> None:
    """Опрос без пауз, окно — два круга; счёт выдачи здесь ни при чём — проверка до покупки
    у своих тестов (`serp/funds`)."""
    monkeypatch.setattr("backend.features.serp.dataforseo.cfg.POLL_INTERVAL_S", 0)
    monkeypatch.setattr("backend.features.serp.dataforseo.cfg.POLL_ATTEMPTS", 2)

    async def enough(*_: Any) -> None:
        return None

    monkeypatch.setattr(segment_serp.funds, "ensure_funds", enough)


async def serp_spend(session: AsyncSession) -> Decimal:
    found = await session.scalar(
        select(func.sum(UsageRecordModel.amount_usd)).where(
            UsageRecordModel.operation == segment_serp.SERP_OPERATION
        )
    )
    return found or Decimal(0)


async def candidates(session: AsyncSession, run_id: int) -> int:
    found = await session.scalar(
        select(func.count()).where(SalesSegmentCandidateModel.run_id == run_id)
    )
    return int(found or 0)


def provider(site: Provider) -> DataForSeoProvider:
    """Новый адаптер — как у повтора задачи: своя память о сосчитанных задачах."""
    return _provider(site)


async def test_paid_serp_that_has_not_come_is_waited_for_and_taken_by_task_numbers(
    session: AsyncSession,
) -> None:
    run = await make_run(session, await hypothesis(session), keywords=(FIRST, SECOND))
    # Второй ключ стоит в очереди провайдера два круга опроса — всё окно первого прохода.
    site = Provider(results=RESULTS, ready={FIRST}, queue_rounds=2)

    with pytest.raises(segment_serp.SerpLateError) as late:
        await segment_serp.collect(session, run, provider(site))

    assert str(late.value) == (
        "выдача оплачена, а 1 из 2 ключей ещё не пришли — следующий проход заберёт их по номерам "
        "задач и второй раз не купит"
    )
    await session.refresh(run)
    trail = run.report["serp"]
    assert not segment_serp.bought(run)
    assert trail["tasks"] == {FIRST: f"task-0-{FIRST}", SECOND: f"task-1-{SECOND}"}
    assert sorted(trail["paid_tasks"]) == sorted(trail["tasks"].values())
    assert trail["paid_usd"] == trail["cost_usd"] == pytest.approx(2 * TASK_COST)
    assert "late_since" in trail
    assert run.report["progress"]["note"] == str(late.value)
    # Расход постановки записан и закоммичен до повтора; кандидатов ещё нет — покупка не закрыта.
    assert await serp_spend(session) == Decimal(str(2 * TASK_COST))
    assert await candidates(session, run.id) == 0

    # Повтор задачи — новый адаптер: задача второго ключа уже готова.
    tally = await segment_serp.collect(session, run, provider(site))
    await session.commit()

    assert site.posts == 1  # второй раз не куплено
    assert tally["lost_keywords"] == []
    assert tally["hosts"] == 2
    # Ответ забора повторяет цену задачи — она уже записана: расход не удвоен.
    assert await serp_spend(session) == Decimal(str(2 * TASK_COST))
    assert tally["cost_usd"] == tally["paid_usd"] == pytest.approx(2 * TASK_COST)
    assert tally["late_since"] == trail["late_since"]
    await session.refresh(run)
    assert segment_serp.bought(run)
    assert await candidates(session, run.id) == 2


async def test_after_the_wait_the_serp_is_taken_without_the_keys_that_never_came(
    session: AsyncSession,
) -> None:
    run = await make_run(session, await hypothesis(session), keywords=(FIRST, SECOND))
    site = Provider(results=RESULTS, ready={FIRST}, queue_rounds=100)
    site._ids |= {"task-a": FIRST, "task-b": SECOND}
    since = datetime.now(UTC) - segment_serp.LATE_WAIT - timedelta(minutes=1)
    paid = {"paid_usd": 0.006, "cost_usd": 0.006, "paid_tasks": ["task-a", "task-b"]}
    run.report = {
        "serp": {
            "tasks": {FIRST: "task-a", SECOND: "task-b"},
            "late_since": since.isoformat(),
            **paid,
        }
    }
    await session.commit()

    tally = await segment_serp.collect(session, run, provider(site))

    assert tally["lost_keywords"] == [SECOND]  # дальше — как раньше: `plan_settle.give_up`
    assert tally["late_since"] == since.isoformat()
    assert site.posts == 0
    assert tally["cost_usd"] == pytest.approx(0.006)


async def test_a_keyword_without_a_task_number_is_not_waited_for(session: AsyncSession) -> None:
    """Ключа нет в ответе, а номера его задачи у прогона нет (провайдер отказал постановке):
    забирать нечего — итог без него, как раньше."""
    run = await make_run(session, await hypothesis(session), keywords=(FIRST, SECOND))
    site = Provider(results=RESULTS, refuse={SECOND})

    tally = await segment_serp.collect(session, run, provider(site))

    assert SECOND not in tally["tasks"]
    assert "late_since" not in tally


@pytest.mark.parametrize(
    ("since", "waits"),
    [
        (None, True),
        (timedelta(hours=1), True),
        (segment_serp.LATE_WAIT + timedelta(seconds=1), False),
        ("не время", False),
    ],
)
async def test_how_long_a_late_serp_is_waited_for(
    session: AsyncSession, since: timedelta | str | None, waits: bool
) -> None:
    run = await make_run(session, await hypothesis(session))
    now = datetime.now(UTC)
    if since is not None:
        mark = since if isinstance(since, str) else (now - since).isoformat()
        run.report = {"serp": {"tasks": {}, "late_since": mark}}
    assert segment_serp.waits(run, now) is waits


async def test_a_late_serp_whose_job_retries_ran_out_is_a_retry_for_the_plan() -> None:
    """Повторы задачи кончились, а выдача так и не пришла: конвейер плана продолжает тот же
    прогон позже (`plan_failures`: временное), а не ставит план на паузу."""
    error = segment_serp.SerpLateError(segment_serp.LATE.format(late=100, total=100))
    words = RETRIES_SPENT.format(why=stop_words(error))

    assert explained(error) == str(error)  # человеку — слова, без имени класса
    assert of_stop(words) is Kind.RETRY
