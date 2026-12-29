"""Сбор продаж проверяет гипотезу до первой покупки и обращения к модели."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from backend.config.judge import JudgeMode
from backend.features.sales.models import SalesHypothesisModel
from backend.features.sales.segment_estimate import NO_SEGMENT
from backend.features.sales.segment_models import Stage
from backend.shared import llm
from sqlalchemy.ext.asyncio import AsyncSession
from tests.test_sales_segment_run import (
    ANSWERS,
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
