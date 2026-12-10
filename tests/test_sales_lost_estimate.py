"""Потерянный платный вызов продаж — в расход оценкой (слово владельца 30.11.2026).

Источник выдачи сам пишет оценку постановки без ответа строкой `estimated` и прибавляет её к
`SerpWatch.lost_usd` (`serp/dataforseo_answers.estimate_lost`). Сбор продаж несёт её в след
прогона на всех трёх путях денег — сбой, «не пришли», итог — и второй строки журнала не пишет:
отчёт сходится с журналом, а потолки плана (`plan_budget.spending` читает отчёт) её видят.
Источник у продаж собирается с операцией продаж. Проверка адреса без вердикта после возможной
доставки — одна проверка оценкой; до сети, 429 и 5xx — ничего: такие Hunter не списывает.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from decimal import Decimal
from typing import Any, cast

import httpx
import pytest
from backend.features.ahrefs.client import AhrefsClient
from backend.features.contacts.provider import ProviderError
from backend.features.core.domain import Stage
from backend.features.sales import segment_jobs, segment_serp, verifier
from backend.features.sales.segment_models import SalesSegmentRunModel
from backend.features.serp import dataforseo
from backend.features.serp.dataforseo import SerpError
from backend.features.serp.modes import SerpMode, serp_cost_usd
from backend.features.serp.protocol import SerpAnswer, SerpProvider, SerpResult, SerpWatch
from sqlalchemy.ext.asyncio import AsyncSession
from tests.conftest import LostBook
from tests.test_sales_segment_run import hypothesis, make_run
from tests.test_sales_serp_late import FIRST, RESULTS, SECOND, quick_polls, serp_spend
from tests.test_sales_verifier import VALID, _script, _verify, pauses
from tests.test_serp_dataforseo import TASK_COST, Provider
from tests.test_serp_lost_estimate import _provider

__all__ = ["pauses", "quick_polls"]

Handler = Callable[[httpx.Request], httpx.Response]

#: Слова сбора после потери — хвост: что будет со следующим проходом.
REBUY = "ответ на постановку не пришёл) — ключи без номера задачи следующий проход купит заново"
#: Сайты ответа, когда источник — заглушка протокола, а не адаптер.
ANSWERS = {
    FIRST: [SerpResult(position=1, url="https://velo-one-sample.kz/")],
    SECOND: [SerpResult(position=1, url="https://velo-two-sample.kz/")],
}


def _pages(run: SalesSegmentRunModel) -> int:
    """Покупаемые страницы прогона — как их считает смета постановки."""
    return run.depth_pages - run.from_page + 1


def _lost_post(site: Provider, *, lost_at: int) -> Handler:
    """Постановка номер `lost_at` уходит без ответа (таймаут чтения), остальное — заглушке."""
    posts = 0

    def answer(request: httpx.Request) -> httpx.Response:
        nonlocal posts
        if request.url.path == dataforseo.POST_PATH:
            posts += 1
            if posts == lost_at:
                raise httpx.ReadTimeout("молчит")
        return site(request)

    return answer


def _sales_source(handler: Handler) -> dataforseo.DataForSeoProvider:
    """Адаптер не в песочнице — в ней денег нет и оценки тоже; операция — продаж."""
    return _provider(handler, operation=segment_serp.SERP_OPERATION)


class SurvivedALoss:
    """Источник, что потерял постановку, а по остальным ключам ответил. Адаптер так не делает —
    потеря у него поднимает ошибку, — но итог и «не пришли» должны сойтись с журналом и тогда."""

    name = "dataforseo"
    mode = SerpMode.STANDARD
    spent = 0.0

    def __init__(
        self, answer: SerpAnswer, *, lost_usd: float, tasks: dict[str, str] | None = None
    ) -> None:
        self.answer = answer
        self.lost_usd = lost_usd
        self.tasks = tasks or {}

    async def search(
        self,
        keywords: Sequence[str],
        country: str,
        *,
        depth_pages: int = 1,
        watch: SerpWatch | None = None,
        **_: Any,
    ) -> SerpAnswer:
        assert watch is not None
        watch.tasks.update(self.tasks)
        watch.lost_usd += self.lost_usd
        return {keyword: list(rows) for keyword, rows in self.answer.items()}


def test_the_sales_serp_source_estimates_on_the_sales_operation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, Any] = {}

    class Source:
        name = "dataforseo"

    def build(_ahrefs: AhrefsClient, *, mode: SerpMode | None = None, operation: str) -> Any:
        seen.update(mode=mode, operation=operation)
        return Source()

    monkeypatch.setattr(segment_jobs, "build_provider", build)
    monkeypatch.setattr("backend.config.serp.SANDBOX", False)

    segment_jobs._serp(cast(AhrefsClient, object()), SerpMode.STANDARD)

    assert seen == {"mode": SerpMode.STANDARD, "operation": "sales_serp"}


async def test_a_lost_post_is_in_the_run_report_and_once_in_the_journal(
    session: AsyncSession, lost_estimates: LostBook
) -> None:
    run = await make_run(session, await hypothesis(session), keywords=(FIRST, SECOND))

    with pytest.raises(SerpError):
        await segment_serp.collect(
            session, run, _sales_source(_lost_post(Provider(results=RESULTS), lost_at=1))
        )

    usd = serp_cost_usd(2, _pages(run), SerpMode.STANDARD)
    assert lost_estimates.rows == [
        {"operation": "sales_serp", "units": None, "amount_usd": usd, "stage": None}
    ]
    await session.refresh(run)
    trail = run.report["serp"]
    assert trail["paid_usd"] == trail["cost_usd"] == pytest.approx(usd)
    # Факта нет: оценку записал источник, сбор второй строки не пишет.
    assert await serp_spend(session) == Decimal(0)
    money = f"${usd:.4f}".replace(".", ",")
    assert run.report["progress"]["note"] == (
        f"выдача упала после оплаты ({money} по смете: {REBUY}"
    )


async def test_a_post_lost_after_a_taken_one_is_bought_again_and_the_report_meets_the_journal(
    session: AsyncSession, lost_estimates: LostBook, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dataforseo, "MAX_TASKS_PER_POST", 1)  # постановка на ключ
    run = await make_run(session, await hypothesis(session), keywords=(FIRST, SECOND))
    site = Provider(results=RESULTS)

    with pytest.raises(SerpError):
        await segment_serp.collect(session, run, _sales_source(_lost_post(site, lost_at=2)))

    lost = serp_cost_usd(1, _pages(run), SerpMode.STANDARD)
    assert [(row["operation"], row["amount_usd"]) for row in lost_estimates.rows] == [
        ("sales_serp", lost)
    ]
    await session.refresh(run)
    trail = run.report["serp"]
    assert list(trail["tasks"]) == [FIRST]
    assert trail["paid_usd"] == trail["cost_usd"] == pytest.approx(TASK_COST + lost)
    assert await serp_spend(session) == Decimal(str(TASK_COST))
    assert run.report["progress"]["note"].endswith(REBUY)

    # Повтор задачи — новый адаптер: первый ключ — по номеру задачи, второй куплен заново.
    tally = await segment_serp.collect(session, run, _sales_source(site))
    await session.commit()

    assert site.posts == 2  # первый ключ второй раз не куплен
    assert tally["hosts"] == 2
    assert tally["paid_usd"] == pytest.approx(TASK_COST + lost)
    assert tally["cost_usd"] == pytest.approx(2 * TASK_COST + lost)
    # Отчёт равен журналу: факты сбора и оценка источника.
    journal = float(await serp_spend(session)) + sum(r["amount_usd"] for r in lost_estimates.rows)
    assert journal == pytest.approx(tally["cost_usd"])


async def test_the_final_tally_counts_a_loss_the_source_survived(session: AsyncSession) -> None:
    run = await make_run(session, await hypothesis(session), keywords=(FIRST, SECOND))
    source = cast(SerpProvider, SurvivedALoss(ANSWERS, lost_usd=0.25))

    tally = await segment_serp.collect(session, run, source)

    assert tally["hosts"] == 2
    assert tally["paid_usd"] == tally["cost_usd"] == pytest.approx(0.25)
    assert await serp_spend(session) == Decimal(0)


async def test_a_late_pass_counts_a_loss_the_source_survived(session: AsyncSession) -> None:
    run = await make_run(session, await hypothesis(session), keywords=(FIRST, SECOND))
    # Второй ключ оплачен задачей и не пришёл — проход ждёт его; потеря — в следе.
    source = SurvivedALoss({FIRST: ANSWERS[FIRST]}, lost_usd=0.25, tasks={SECOND: "task-second"})

    with pytest.raises(segment_serp.SerpLateError):
        await segment_serp.collect(session, run, cast(SerpProvider, source))

    await session.refresh(run)
    trail = run.report["serp"]
    assert trail["paid_usd"] == trail["cost_usd"] == pytest.approx(0.25)
    assert await serp_spend(session) == Decimal(0)


async def test_a_verdict_lost_after_it_may_have_reached_hunter_is_one_check_by_estimate(
    lost_estimates: LostBook,
) -> None:
    handler, seen = _script(httpx.ReadTimeout("долго"), VALID)

    with pytest.raises(ProviderError):
        await _verify(handler)

    assert len(seen) == 1
    assert lost_estimates.rows == [
        {"operation": verifier.OPERATION, "units": 1, "amount_usd": None, "stage": Stage.SALES}
    ]


@pytest.mark.parametrize(
    "trouble",
    [httpx.ConnectError("сети нет"), httpx.Response(500), httpx.Response(429)],
    ids=["до сети", "5xx", "429"],
)
async def test_a_check_hunter_did_not_take_is_not_estimated(
    trouble: httpx.Response | Exception, lost_estimates: LostBook
) -> None:
    handler, _ = _script(trouble, trouble, trouble)  # повторы временного отказа — все мимо

    with pytest.raises(ProviderError):
        await _verify(handler)

    assert lost_estimates.rows == []
