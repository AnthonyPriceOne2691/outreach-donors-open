"""Сбор продаж проверяет гипотезу до покупки и сохраняет расход при сбое записи выдачи."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from backend.config.judge import JudgeMode
from backend.features.core.models.ops import UsageRecordModel
from backend.features.sales import segment_serp
from backend.features.sales.models import SalesHypothesisModel
from backend.features.sales.segment_estimate import NO_SEGMENT
from backend.features.sales.segment_models import (
    SalesSegmentCandidateModel,
    SalesSegmentRunModel,
    Stage,
)
from backend.features.sales.segment_spend import spend_rows
from backend.features.serp.modes import SerpMode
from backend.features.serp.protocol import SerpAnswer, SerpWatch
from backend.shared import llm
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from tests.test_sales_segment_progress import rows
from tests.test_sales_segment_run import (
    ANSWERS,
    KEYWORD,
    SHOP,
    Model,
    Sites,
    _network,
    go,
    hypothesis,
    make_run,
    serp,
    web,
)

__all__ = ["_network", "web"]


class CountedModel(Model):
    requests_seen = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests_seen += 1
        return super().__call__(request)


@pytest.mark.parametrize("mode", [JudgeMode.SHADOW, JudgeMode.ENFORCE])
@pytest.mark.parametrize("description", [None, "", "  \t\n"], ids=["erased", "empty", "spaces"])
async def test_missing_description_stops_before_spending(
    session: AsyncSession,
    web: Sites,
    monkeypatch: pytest.MonkeyPatch,
    mode: JudgeMode,
    description: str | None,
) -> None:
    owner = await hypothesis(session)
    run = await make_run(session, owner)
    run.mode = mode.value
    await session.commit()
    owner.description = description
    await session.commit()
    found = serp(SHOP)
    model = CountedModel(ANSWERS)
    probe = AsyncMock(return_value=None)
    monkeypatch.setattr(llm, "unready", probe)

    await go(session, run, found, model)
    await session.refresh(run)

    assert found.calls == []
    assert model.requests_seen == 0
    probe.assert_not_awaited()
    assert run.stage == Stage.STOPPED
    assert run.finished_at is not None
    assert run.error == f"прогон остановлен: {NO_SEGMENT}"
    assert "serp" not in run.report


async def test_missing_hypothesis_stops_before_spending(
    session: AsyncSession, web: Sites, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = await hypothesis(session)
    run = await make_run(session, owner)
    run.mode = JudgeMode.ENFORCE.value
    await session.commit()
    original_get = session.get

    # RESTRICT не даёт удалить гипотезу с прогоном. Имитируем только отсутствие при чтении.
    async def missing(entity: Any, ident: Any, **kwargs: Any) -> Any:
        if entity is SalesHypothesisModel and ident == owner.id:
            return None
        return await original_get(entity, ident, **kwargs)

    monkeypatch.setattr(session, "get", missing)
    probe = AsyncMock(return_value=None)
    monkeypatch.setattr(llm, "unready", probe)
    found = serp(SHOP)
    model = CountedModel(ANSWERS)

    await go(session, run, found, model)
    await session.refresh(run)

    assert found.calls == []
    assert model.requests_seen == 0
    probe.assert_not_awaited()
    assert run.stage == Stage.STOPPED
    assert run.finished_at is not None
    assert run.error == "прогон остановлен: гипотеза не найдена"
    assert "serp" not in run.report


async def test_unready_judge_stops_before_purchase(
    session: AsyncSession, web: Sites, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = await make_run(session, await hypothesis(session))
    run.mode = JudgeMode.ENFORCE.value
    await session.commit()
    reason = "модель судьи временно недоступна"
    probe = AsyncMock(return_value=reason)
    monkeypatch.setattr(llm, "unready", probe)
    found = serp(SHOP)
    model = CountedModel(ANSWERS)

    await go(session, run, found, model)
    await session.refresh(run)

    probe.assert_awaited_once()
    assert found.calls == []
    assert model.requests_seen == 0
    assert run.stage == Stage.STOPPED
    assert run.error == reason
    assert run.finished_at is not None


async def test_disabled_judge_still_allows_collection_without_description(
    session: AsyncSession, web: Sites, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = await hypothesis(session)
    run = await make_run(session, owner)
    run.mode = JudgeMode.OFF.value
    owner.description = None
    await session.commit()
    probe = AsyncMock(return_value=None)
    monkeypatch.setattr(llm, "unready", probe)
    found = serp(SHOP)
    model = CountedModel(ANSWERS)

    await go(session, run, found, model)
    await session.refresh(run)

    assert len(found.calls) == 1
    assert model.requests_seen == 0
    probe.assert_not_awaited()
    assert run.stage == Stage.DONE
    assert run.error is None


@dataclass
class PaidPages:
    """Успешная выдача. В LIVE платим каждый раз, в STANDARD забираем задачу по номеру."""

    mode: SerpMode
    name: str = "fake-pages"
    spent: float = 0.0
    purchases: int = 0
    calls: int = 0

    async def search(
        self,
        keywords: Sequence[str],
        country: str,
        *,
        depth_pages: int = 1,
        start_page: int = 1,
        watch: SerpWatch | None = None,
    ) -> SerpAnswer:
        assert watch is not None
        assert list(keywords) == [KEYWORD]
        assert (start_page, depth_pages) == (1, 1)
        self.calls += 1
        if self.mode is SerpMode.LIVE or KEYWORD not in watch.tasks:
            self.purchases += 1
            self.spent += 0.002
            if self.mode is SerpMode.STANDARD:
                await watch.posted({KEYWORD: "task-1"})
                watch.paid.add("task-1")
        else:
            assert watch.tasks == {KEYWORD: "task-1"}
            assert watch.paid == {"task-1"}
        return rows(SHOP)


async def _check_spend(session: AsyncSession, run: SalesSegmentRunModel, purchases: int) -> None:
    amounts = await session.scalars(
        select(UsageRecordModel.amount_usd)
        .where(UsageRecordModel.operation == "sales_serp")
        .order_by(UsageRecordModel.id)
    )
    assert list(amounts) == [Decimal("0.0020")] * purchases
    expected = 0.002 * purchases
    assert run.report["serp"]["cost_usd"] == pytest.approx(expected)
    panel = {row.item: row for row in spend_rows(run)}
    assert panel["serp"].fact_usd == pytest.approx(expected)
    assert panel["money"].fact_usd == pytest.approx(expected)


@pytest.mark.parametrize(
    ("mode", "committed", "purchases", "calls"),
    [
        (SerpMode.LIVE, False, 2, 2),
        (SerpMode.LIVE, True, 1, 1),
        (SerpMode.STANDARD, False, 1, 2),
    ],
    ids=["live-rollback", "live-lost-confirmation", "standard-rollback"],
)
async def test_paid_pages_survive_final_commit_failure(
    session: AsyncSession,
    web: Sites,
    monkeypatch: pytest.MonkeyPatch,
    mode: SerpMode,
    committed: bool,
    purchases: int,
    calls: int,
) -> None:
    connection = await session.connection()
    # Откат прохода должен сохранить внешнюю транзакцию штатной фикстуры.
    async with AsyncSession(
        bind=connection, join_transaction_mode="create_savepoint", expire_on_commit=False
    ) as worker:
        await _check_final_commit_failure(worker, monkeypatch, mode, committed, purchases, calls)
    assert connection.in_transaction()


async def _check_final_commit_failure(
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    mode: SerpMode,
    committed: bool,
    purchases: int,
    calls: int,
) -> None:
    run = await make_run(session, await hypothesis(session))
    run.mode = JudgeMode.OFF.value
    run.depth_pages = 1
    await session.commit()
    found = PaidPages(mode)
    commit = session.commit
    failed = False

    async def fail_final_commit() -> None:
        nonlocal failed
        if failed or not segment_serp.bought(run):
            await commit()
            return
        failed = True
        await session.flush()
        if committed:
            await commit()
        raise ConnectionError("обрыв при записи итога выдачи")

    with monkeypatch.context() as patch:
        patch.setattr(session, "commit", fail_final_commit)
        with pytest.raises(ConnectionError, match="обрыв при записи итога выдачи"):
            await go(session, run, found, Model(ANSWERS))

    # Отбрасываем незавершённую транзакцию, как при завершении задачи воркера.
    await session.rollback()
    await session.refresh(run)
    assert failed
    assert (found.calls, found.purchases) == (1, 1)
    assert found.spent == pytest.approx(0.002)
    assert segment_serp.bought(run) is committed
    await _check_spend(session, run, 1)
    count = select(func.count()).where(SalesSegmentCandidateModel.run_id == run.id)
    assert await session.scalar(count) == int(committed)
    if not committed:
        assert run.report["serp"]["paid_usd"] == pytest.approx(0.002)
        note = run.report["progress"]["note"]
        if mode is SerpMode.LIVE:
            assert "купит её заново" in note
        else:
            assert "второй раз не купит" in note
            assert run.report["serp"]["paid_tasks"] == ["task-1"]

    await go(session, run, found, Model(ANSWERS))
    await session.refresh(run)
    assert run.stage == Stage.DONE
    assert segment_serp.bought(run)
    assert (found.calls, found.purchases) == (calls, purchases)
    assert found.spent == pytest.approx(0.002 * purchases)
    assert await session.scalar(count) == 1
    await _check_spend(session, run, purchases)
    if not committed:
        assert run.report["serp"]["paid_usd"] == pytest.approx(0.002)
    assert "note" not in run.report["progress"]
