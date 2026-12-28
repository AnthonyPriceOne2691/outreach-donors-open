"""Сводка Hunter на синтетическом журнале расхода и снимке PostgreSQL."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from backend.cli.facts_hunter import SELECT
from backend.config import sales as sales_cfg
from backend.features.contacts.hunter_account import remember, snapshot
from backend.features.core import hunter_cap, usage
from backend.features.core.domain import UsageProvider
from backend.features.core.models.ops import HunterCapModel, UsageRecordModel
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from tests.test_hunter_account import NOW, _account

START = datetime(2026, 10, 19, tzinfo=UTC)
RESET = datetime(2026, 11, 19, tzinfo=UTC)
OPERATIONS = ("sales_verify", "contacts_verify", "contacts_search")
STATES = ("fact", "estimated", "reserved")


@pytest.fixture(autouse=True)
def _no_default_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sales_cfg, "VERIFIER_MONTH_CAP", "")


async def _report(session: AsyncSession) -> dict[int, int]:
    await session.flush()
    configured = hunter_cap.env_cap()
    fallback = configured if isinstance(configured, int) else None
    result = await session.execute(text(SELECT), {"fallback_cap": fallback})
    rows = result.tuples().all()
    assert all(len(row) == 2 for row in rows)
    assert all(type(value) is int for row in rows for value in row)
    assert len({code for code, _ in rows}) == len(rows)
    return dict(rows)


def _spend(
    session: AsyncSession,
    operation: str,
    units: int,
    *,
    state: str = "fact",
    at: datetime = NOW,
) -> UsageRecordModel:
    row = usage.record(session, operation=operation, units=units)
    row.created_at = at
    row.state = state
    return row


async def test_all_operations_states_and_units(session: AsyncSession) -> None:
    await remember(session, _account(credits_left="749.51"), at=NOW)
    session.add(HunterCapModel(verify_cap=700))
    expected = {1: 700, 2: 25049, 3: 100000, 4: 74951}
    for group, operation in enumerate(OPERATIONS, start=1):
        for offset, state in enumerate(STATES, start=1):
            code = 10 * group + offset
            _spend(session, operation, code, state=state)
            _spend(session, operation, 2, state=state)
            expected[code] = 2
            expected[code + 100] = code + 2
    _spend(session, "sales_verify", 500).system = "other-system"
    _spend(session, "contacts_search", 600).provider = UsageProvider.AHREFS
    before = await snapshot(session)
    assert await _report(session) == expected
    assert await snapshot(session) == before
    assert await hunter_cap.verify_month_cap(session) == expected[1]


async def test_cycle_boundaries_in_utc(session: AsyncSession) -> None:
    await session.execute(text("SET LOCAL TIME ZONE 'Europe/Moscow'"))
    await remember(session, _account(), at=NOW)
    tick = timedelta(microseconds=1)
    _spend(session, "sales_verify", 100, at=START - tick)
    _spend(session, "sales_verify", 3, at=START)
    _spend(session, "sales_verify", 4, at=RESET - tick)
    _spend(session, "sales_verify", 200, at=RESET)
    found = await _report(session)
    assert (found[11], found[111]) == (2, 7)
    assert (found[21], found[121]) == (0, 0)


async def test_cycle_start_clamps_to_leap_day(session: AsyncSession) -> None:
    # Отсчёт 31 дня вместо календарного месяца захватит ещё и 28 февраля.
    start = datetime(2024, 2, 29, tzinfo=UTC)
    reset = datetime(2024, 3, 30, tzinfo=UTC)
    tick = timedelta(microseconds=1)
    await remember(session, _account(), at=start)
    await session.flush()
    await session.execute(
        text("UPDATE hunter_account_snapshot SET reset_on = DATE '2024-03-30' WHERE id = 1")
    )
    _spend(session, "contacts_verify", 100, at=start - tick)
    _spend(session, "contacts_verify", 3, at=start)
    _spend(session, "contacts_verify", 5, at=reset - tick)
    _spend(session, "contacts_verify", 200, at=reset)
    found = await _report(session)
    assert (found[21], found[121]) == (2, 8)


async def test_zero_fallback_cap_keeps_snapshot_and_usage(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    # NULLIF(fallback_cap, 0) потеряет известный предел при пустой истории настроек.
    monkeypatch.setattr(sales_cfg, "VERIFIER_MONTH_CAP", "0")
    await remember(session, _account(), at=NOW)
    _spend(session, "sales_verify", 4)
    found = await _report(session)
    assert found[1] == 0
    assert await hunter_cap.verify_month_cap(session) == 0
    assert (found[2], found[3], found[4]) == (25050, 100000, 74950)
    assert (found[11], found[111]) == (1, 4)
    assert len(found) == 22


async def test_no_snapshot_keeps_only_known_cap(session: AsyncSession) -> None:
    _spend(session, "contacts_verify", 8)
    assert await _report(session) == {}
    session.add(HunterCapModel(verify_cap=150))
    assert await _report(session) == {1: 150}


async def test_no_cap_keeps_account_and_usage(session: AsyncSession) -> None:
    await remember(session, _account(), at=NOW)
    _spend(session, "contacts_search", 7)
    found = await _report(session)
    assert 1 not in found
    assert (found[2], found[3], found[4]) == (25050, 100000, 74950)
    assert (found[31], found[131]) == (1, 7)
    assert len(found) == 21


async def test_latest_cap_including_zero_overrides_fallback(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sales_cfg, "VERIFIER_MONTH_CAP", "1500")
    assert await _report(session) == {1: 1500}
    for cap in (250, 0):
        session.add(HunterCapModel(verify_cap=cap))
        assert await _report(session) == {1: cap}
        assert await hunter_cap.verify_month_cap(session) == cap


async def test_no_credit_pool_does_not_report_verifications_as_credits(
    session: AsyncSession,
) -> None:
    await remember(session, _account(credits_left=None), at=NOW)
    _spend(session, "contacts_verify", 3)
    found = await _report(session)
    assert not {2, 3, 4}.intersection(found)
    assert (found[21], found[121]) == (1, 3)


async def test_only_integer_pairs(session: AsyncSession) -> None:
    await remember(session, _account(), at=NOW)
    session.add(HunterCapModel(verify_cap=1000))
    await session.flush()
    result = await session.execute(text(SELECT), {"fallback_cap": None})
    rows = result.all()
    assert len(rows) == 22
    for row in rows:
        assert len(row) == 2
        assert all(type(value) is int for value in row)
