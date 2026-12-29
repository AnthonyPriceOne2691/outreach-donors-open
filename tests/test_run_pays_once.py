"""Остановка и продолжение одного прогона на синтетической платной выдаче."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

import pytest
from backend.features.core.domain import RunStatus, Stage
from backend.features.core.models.ops import UsageRecordModel
from backend.features.core.models.run import RunModel
from backend.features.donors.repository import DonorRepository
from backend.features.runs.exclusions import Exclusions
from backend.features.runs.pipeline import RunDeps, RunRequest, execute_run
from backend.features.runs.repository import RunRepository
from backend.features.serp.protocol import SerpAnswer, SerpResult, SerpWatch
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from tests.committed_db import committed_sessions
from tests.test_execute_run import GOOD, T, _ahrefs, _settings_id


class InterruptedRunError(RuntimeError):
    """Принудительная остановка воркера в выбранной точке."""


@dataclass
class Orders:
    posted: int = 0
    fetched: list[str] = field(default_factory=list)


class PaidSearch:
    name = "synthetic"

    def __init__(self, orders: Orders, stop: str = "") -> None:
        self.orders = orders
        self.stop = stop
        self.spent = 0.0

    async def search(
        self,
        keywords: Sequence[str],
        country: str,
        *,
        depth_pages: int = 1,
        start_page: int = 1,
        watch: SerpWatch | None = None,
    ) -> SerpAnswer:
        assert list(keywords) == ["key"]
        assert country == "us"
        assert (start_page, depth_pages) == (1, 1)
        if self.stop == "before":
            raise InterruptedRunError(self.stop)
        watch = watch or SerpWatch()
        if "key" not in watch.tasks:
            self.orders.posted += 1
            task = f"order-{self.orders.posted}"
            self.spent += 0.25
            watch.paid.add(task)
            await watch.posted({"key": task})
            if self.stop == "posted":
                raise InterruptedRunError(self.stop)
        task = watch.tasks["key"]
        self.orders.fetched.append(task)
        if task not in watch.paid:
            self.spent += 0.25
            watch.paid.add(task)
        return {"key": [SerpResult(1, "https://example.com/article", title="Example")]}


class InterruptedRepository(RunRepository):
    def __init__(self, session: AsyncSession, stop: str) -> None:
        super().__init__(session)
        self.stop = stop
        self.has_answer = False

    async def save_candidates(self, run: RunModel, candidates: dict[str, Any]) -> None:
        await super().save_candidates(run, candidates)
        self.has_answer = True
        if self.stop == "answered":
            raise InterruptedRunError(self.stop)

    async def session_commit(self) -> None:
        await super().session_commit()
        if self.has_answer and self.stop == "committed":
            raise InterruptedRunError(self.stop)


def _deps(session: AsyncSession, runs: RunRepository, provider: PaidSearch) -> RunDeps:
    return RunDeps(
        provider=provider,
        client=_ahrefs({"example.com": GOOD}),
        donors=DonorRepository(session),
        runs=runs,
        exclusions=Exclusions(session),
    )


async def _charges(session: AsyncSession, run_id: int) -> list[float]:
    amounts = await session.scalars(
        select(UsageRecordModel.amount_usd).where(
            UsageRecordModel.run_id == run_id,
            UsageRecordModel.operation == "serp_search",
        )
    )
    return [float(amount) for amount in amounts if amount is not None]


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", ["before", "posted", "answered", "committed"])
async def test_resume_pays_once(stop: str) -> None:
    orders = Orders()
    async with committed_sessions() as factory:
        async with factory() as first:
            runs = InterruptedRepository(first, stop)
            settings_id = await _settings_id(first)
            run = await runs.create_run(
                stage=Stage.DONORS, settings_id=settings_id, keywords=["key"], country="us"
            )
            run_id = run.id
            await first.commit()
            deps = _deps(first, runs, PaidSearch(orders, stop))
            request = RunRequest(["key"], "us", T, settings_id, run=run)
            with pytest.raises(InterruptedRunError, match=stop):
                await execute_run(deps, request)
            await first.rollback()
            await deps.client.aclose()

        # Новая сессия и новый адаптер не могут использовать память погибшего воркера.
        async with factory() as second:
            resumed = RunRepository(second)
            saved = await resumed.get(run_id)
            assert orders.posted == (0 if stop == "before" else 1)
            if stop == "committed":
                assert saved.candidates is not None
                assert saved.candidates["cost_usd"] == 0.25
                assert await _charges(second, run_id) == [0.25]
            else:
                assert saved.candidates is None
                assert await _charges(second, run_id) == []
            if stop in {"posted", "answered"}:
                assert saved.stats is not None
                assert saved.stats["serp_pending"]["tasks"] == {"key": "order-1"}
            deps = _deps(second, resumed, PaidSearch(orders))
            request = RunRequest(["key"], "us", T, settings_id, run=saved)
            report = await execute_run(deps, request)
            await deps.client.aclose()
            assert report.plan.candidates.hosts == ["example.com"]
            assert report.plan.candidates.cost_usd == 0.25
            assert orders.posted == 1
            assert orders.fetched == ["order-1"] * (2 if stop == "answered" else 1)

        async with factory() as check:
            finished = await RunRepository(check).get(run_id)
            assert finished.status is RunStatus.DONE
            assert finished.stats is not None
            assert finished.stats["serp_cost_usd"] == 0.25
            assert "serp_pending" not in finished.stats
            assert finished.candidates is not None
            assert finished.candidates["cost_usd"] == 0.25
            assert await _charges(check, run_id) == [0.25]
