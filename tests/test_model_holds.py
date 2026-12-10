"""Резервы вызовов модели в базе (`core/usage_holds.LEDGER`, `usage_holds.expire`; слово владельца 28.11.2026).

До вызова — строка `reserved` худшего случая своей фиксацией; после — снять или оставить оценкой
(`estimated`); резерв, не закрытый к сроку, сторож разбора мёртвых переводит в оценку. Потолки
модели считают резервы и оценки наравне со счётом.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest
from backend.config import llm as llm_cfg
from backend.features.core import llm_caps, usage, usage_holds
from backend.features.core.domain import Stage, UsageProvider
from backend.features.core.models.ops import (
    USAGE_ESTIMATED,
    USAGE_FACT,
    USAGE_RESERVED,
    UsageRecordModel,
)
from backend.shared import llm_spend
from backend.shared.llm import post_chat, worst_tokens
from backend.shared.numbers import spaced
from backend.workers import reaper
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from tests.conftest import model_fact
from tests.migration_helpers import columns_down_and_up
from tests.test_llm_cap import _run

REVISION = "2e2c304e1a1c_usage_holds.py"

#: Сама запись оценки: автофикстура `lost_estimates` подменяет её в каждом тесте памятью.
REAL_ESTIMATE = usage_holds.estimate


def _hold(
    operation: str = "site_judge", *, tokens: int = 5_000, sec: float = 600.0
) -> llm_spend.Hold:
    return llm_spend.Hold(
        call_id="od-" + "0" * 32,
        model="gpt-6-luna",
        operation=operation,
        tokens=tokens,
        topic="проверка",
        deadline_sec=sec,
    )


@pytest.fixture
async def factory(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Учёт пишет своей сессией (`usage_holds.SessionFactory`) — здесь она на соединении теста: строки
    видны тесту и уходят вместе с его откатом."""
    made = async_sessionmaker(bind=await session.connection(), expire_on_commit=False)
    monkeypatch.setattr(usage_holds, "SessionFactory", made)
    return made


async def _row(session: AsyncSession, hold_id: int) -> UsageRecordModel | None:
    session.expire_all()
    return await session.get(UsageRecordModel, hold_id)


async def _overdue(session: AsyncSession, hold_id: int) -> None:
    """Срок резерва — в прошлом, как у процесса, упавшего посреди вызова."""
    await session.execute(
        update(UsageRecordModel)
        .where(UsageRecordModel.id == hold_id)
        .values(deadline=datetime.now(UTC) - timedelta(minutes=1))
    )


class TestTheReserve:
    async def test_is_written_before_the_call_with_its_mark_and_deadline(
        self, session: AsyncSession, factory: Any
    ) -> None:
        before = datetime.now(UTC)

        hold_id = await usage_holds.LEDGER.reserve(_hold(tokens=7_000, sec=600.0))

        row = await _row(session, hold_id)
        assert row is not None
        assert (row.state, row.operation, row.units) == (USAGE_RESERVED, "site_judge", 7_000)
        assert row.provider is UsageProvider.LLM
        assert row.call_id == "od-" + "0" * 32
        assert row.deadline is not None
        assert (
            before + timedelta(seconds=590)
            <= row.deadline
            <= datetime.now(UTC) + timedelta(seconds=610)
        )

    async def test_an_answer_releases_it(self, session: AsyncSession, factory: Any) -> None:
        hold_id = await usage_holds.LEDGER.reserve(_hold())

        await usage_holds.LEDGER.release(hold_id)

        assert await _row(session, hold_id) is None

    async def test_a_paid_outcome_keeps_it_as_an_estimate(
        self, session: AsyncSession, factory: Any
    ) -> None:
        hold_id = await usage_holds.LEDGER.reserve(_hold())

        await usage_holds.LEDGER.keep(hold_id)

        row = await _row(session, hold_id)
        assert row is not None
        assert (row.state, row.deadline, row.units) == (USAGE_ESTIMATED, None, 5_000)

    async def test_a_late_settlement_does_not_undo_the_sweeper(
        self, session: AsyncSession, factory: Any
    ) -> None:
        hold_id = await usage_holds.LEDGER.reserve(_hold())
        await _overdue(session, hold_id)
        await usage_holds.expire(session, now=datetime.now(UTC))

        await usage_holds.LEDGER.release(hold_id)

        row = await _row(session, hold_id)
        assert row is not None
        assert row.state == USAGE_ESTIMATED

    async def test_only_a_model_operation_is_reserved(self, factory: Any) -> None:
        with pytest.raises(usage.UnknownOperationError):
            await usage_holds.LEDGER.reserve(_hold("serp_search"))


class TestTheBill:
    """Ответ пришёл — резерв становится счётом в самом вызове (30.11.2026): токены ответа,
    прогон и этап области вызова — те, что записал резерв."""

    async def test_turns_the_reserve_into_the_bill_with_its_stage(
        self, session: AsyncSession, factory: Any
    ) -> None:
        hold = replace(_hold("letter_rewrite"), stage=Stage.ADVERTISERS.value)
        hold_id = await usage_holds.LEDGER.reserve(hold)

        await usage_holds.LEDGER.fact(hold_id, 321)

        row = await _row(session, hold_id)
        assert row is not None
        assert (row.state, row.units, row.deadline) == (USAGE_FACT, 321, None)
        assert row.stage is Stage.ADVERTISERS

    async def test_a_late_answer_replaces_the_sweepers_estimate(
        self, session: AsyncSession, factory: Any
    ) -> None:
        hold_id = await usage_holds.LEDGER.reserve(_hold())
        await _overdue(session, hold_id)
        await usage_holds.expire(session, now=datetime.now(UTC))

        await usage_holds.LEDGER.fact(hold_id, 900)

        row = await _row(session, hold_id)
        assert row is not None
        assert (row.state, row.units) == (USAGE_FACT, 900)


class TestTheStrictCap:
    """Худший случай вызова вместе с потраченным — в пределах потолка, иначе резерва нет и вызова
    нет: `LlmCapExceededError`, как у предварительной проверки (30.11.2026)."""

    @pytest.fixture(autouse=True)
    def _caps(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(llm_cfg, "DAILY_TOKEN_CAP", 10_000)
        monkeypatch.setattr(llm_cfg, "RUN_TOKEN_CAP", 0)

    async def _saved(self, monkeypatch: pytest.MonkeyPatch, saved: llm_caps.Block) -> None:
        async def in_base(session: AsyncSession) -> llm_caps.Block:
            return saved

        monkeypatch.setattr(llm_caps, "_in_base", in_base)

    async def test_the_general_cap_counts_the_worst_case_with_the_spent(
        self, session: AsyncSession, factory: Any
    ) -> None:
        model_fact(session, operation="reply_parse", tokens=4_000)
        await session.flush()
        await usage_holds.LEDGER.reserve(_hold(tokens=5_000))

        with pytest.raises(
            usage.LlmCapExceededError, match=f"осталось {spaced(1_000)} из {spaced(10_000)}"
        ):
            await usage_holds.LEDGER.reserve(_hold(tokens=1_001))
        assert await usage.llm_tokens_spent(session) == 9_000

    async def test_a_saved_block_judges_the_part_of_the_call(
        self, session: AsyncSession, factory: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await self._saved(monkeypatch, llm_caps.Block(100_000, 10, 20, 30))
        await usage_holds.LEDGER.reserve(_hold("sales_segment_judge", tokens=9_000))

        with pytest.raises(usage.LlmCapExceededError, match="«Продажи»"):
            await usage_holds.LEDGER.reserve(_hold("sales_judge", tokens=1_001))
        assert await usage_holds.LEDGER.reserve(_hold("site_judge", tokens=29_000))

    async def test_a_run_cap_counts_the_run_of_the_call_area(
        self, session: AsyncSession, factory: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(llm_cfg, "DAILY_TOKEN_CAP", 0)
        monkeypatch.setattr(llm_cfg, "RUN_TOKEN_CAP", 3_000)
        run_id = await _run(session)
        model_fact(session, operation="site_judge", tokens=2_500, run_id=run_id)
        await session.flush()

        with pytest.raises(usage.LlmCapExceededError, match=f"прогон №{run_id}"):
            await usage_holds.LEDGER.reserve(replace(_hold(tokens=600), run_id=run_id))
        assert await usage_holds.LEDGER.reserve(_hold(tokens=600))


class TestTheSweeper:
    async def test_takes_only_overdue_reserves(self, session: AsyncSession, factory: Any) -> None:
        overdue = await usage_holds.LEDGER.reserve(_hold())
        fresh = await usage_holds.LEDGER.reserve(_hold())
        fact = model_fact(session, operation="site_judge", tokens=300)
        await session.flush()
        await _overdue(session, overdue)

        moved = await usage_holds.expire(session, now=datetime.now(UTC))

        assert moved == 1
        states = {
            hold_id: (await _row(session, hold_id)).state  # type: ignore[union-attr]
            for hold_id in (overdue, fresh, fact.id)
        }
        assert states == {overdue: USAGE_ESTIMATED, fresh: USAGE_RESERVED, fact.id: USAGE_FACT}

    async def test_the_reaper_pass_runs_it(self, session: AsyncSession, factory: Any) -> None:
        hold_id = await usage_holds.LEDGER.reserve(_hold())
        await _overdue(session, hold_id)

        await reaper._expire_model_holds(factory)

        row = await _row(session, hold_id)
        assert row is not None
        assert row.state == USAGE_ESTIMATED


class TestTheCaps:
    async def test_see_reserves_and_estimates_like_facts(
        self, session: AsyncSession, factory: Any
    ) -> None:
        since = datetime.now(UTC) - timedelta(minutes=5)
        before = await usage.llm_tokens_spent(session, since=since)
        before_parts = await usage.spent_by_part(session, since=since)
        kept = await usage_holds.LEDGER.reserve(_hold(tokens=4_000))
        await usage_holds.LEDGER.keep(kept)
        await usage_holds.LEDGER.reserve(_hold("sales_segment_judge", tokens=6_000))
        model_fact(session, operation="site_judge", tokens=1_000)
        await session.flush()

        assert await usage.llm_tokens_spent(session, since=since) == before + 11_000
        parts = await usage.spent_by_part(session, since=since)
        assert parts[llm_caps.PART_OUTREACH] == before_parts[llm_caps.PART_OUTREACH] + 5_000
        assert parts[llm_caps.PART_SALES] == before_parts[llm_caps.PART_SALES] + 6_000


class TestEndToEnd:
    async def test_a_lost_answer_lands_as_an_estimate(
        self, session: AsyncSession, factory: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(llm_spend, "_ledger", [usage_holds.LEDGER])
        payload = {"model": "gpt-6-luna", "messages": [], "max_completion_tokens": 500}

        class Lost:
            async def post(self, *args: object, **kwargs: object) -> httpx.Response:
                raise httpx.ReadTimeout("молчит")

        answer = await post_chat(
            Lost(),  # type: ignore[arg-type]
            api_key="sk-test",  # pragma: allowlist secret
            payload=payload,
            topic="проверка",
            operation="site_judge",
        )

        session.expire_all()
        rows = (
            await session.scalars(
                select(UsageRecordModel).where(UsageRecordModel.state == USAGE_ESTIMATED)
            )
        ).all()
        assert [(row.operation, row.units) for row in rows] == [
            ("site_judge", worst_tokens(payload))
        ]
        assert rows[0].call_id is not None
        assert rows[0].call_id.startswith("od-")
        assert getattr(answer, "lost", False)


class TestALostDataCall:
    """Платный вызов данных без ответа (выдача, Hunter; 30.11.2026) — строка оценкой своей фиксацией."""

    async def test_is_an_estimate_row_of_its_own(self, session: AsyncSession, factory: Any) -> None:
        await REAL_ESTIMATE(operation="serp_search", topic="выдача", amount_usd=0.012)
        await REAL_ESTIMATE(
            operation="contacts_search", topic="адреса", units=1, stage=Stage.ADVERTISERS
        )

        session.expire_all()
        rows = (
            await session.scalars(
                select(UsageRecordModel)
                .where(UsageRecordModel.state == USAGE_ESTIMATED)
                .order_by(UsageRecordModel.id)
            )
        ).all()
        assert [(r.operation, r.units, r.amount_usd, r.stage) for r in rows] == [
            ("serp_search", None, Decimal("0.012"), Stage.DONORS),  # этап — по операции
            ("contacts_search", 1, None, Stage.ADVERTISERS),
        ]

    async def test_a_failed_write_is_only_logged(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        def down() -> Any:
            raise ConnectionRefusedError("база учёта не отвечает")

        monkeypatch.setattr(usage_holds, "SessionFactory", down)

        await REAL_ESTIMATE(operation="serp_search", topic="выдача", amount_usd=0.012)

        assert "оценка потерянного платного вызова не записана" in caplog.text


async def test_the_revision_goes_down_and_up(session: AsyncSession) -> None:
    connection = await session.connection()
    columns = {"state", "call_id", "deadline"}

    down, up = await connection.run_sync(
        lambda sync: columns_down_and_up(sync, REVISION, "usage_records", columns)
    )

    assert (down, up) == (set(), columns)
