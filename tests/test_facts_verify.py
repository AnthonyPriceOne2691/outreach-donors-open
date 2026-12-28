"""Дневные записи проверок и текущие ожидания на синтетических данных PostgreSQL."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from backend.cli.facts_verify import SELECT
from backend.features.core import usage
from backend.features.sales import verify_again
from backend.features.sales.models import SalesHypothesisModel
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from tests.test_sales_cleaning import World

START = datetime(2026, 12, 9, tzinfo=UTC)
STOP = datetime(2026, 12, 28, tzinfo=UTC)
TICK = timedelta(microseconds=1)


@pytest.fixture
async def world(session: AsyncSession) -> World:
    hypothesis = SalesHypothesisModel(name="Проверки по дням")
    session.add(hypothesis)
    await session.flush()
    return World(session, hypothesis)


def _record(session: AsyncSession, operation: str, at: datetime, units: int = 1) -> None:
    row = usage.record(session, operation=operation, units=units)
    row.created_at = at


async def _check(session: AsyncSession, expected: dict[int, tuple[int, int, int]]) -> None:
    await session.flush()
    rows = (await session.execute(text(SELECT))).tuples().all()
    assert len(rows) == 19
    assert all(len(row) == 4 for row in rows)
    assert all(type(value) is int for row in rows for value in row)
    assert rows == [(day, *expected.get(day, (0, 0, 0))) for day in range(20261209, 20261228)]


async def test_empty_period_returns_all_days_with_zeroes(session: AsyncSession) -> None:
    await _check(session, {})


async def test_period_boundaries_and_midnight_are_utc(session: AsyncSession) -> None:
    await session.execute(text("SET LOCAL TIME ZONE 'Asia/Tokyo'"))
    midnight = START + timedelta(days=1)
    _record(session, "sales_verify", START - TICK)
    _record(session, "sales_verify", START)
    _record(session, "contacts_verify", midnight - TICK)
    _record(session, "contacts_verify", midnight)
    _record(session, "sales_verify", STOP - TICK)
    _record(session, "contacts_verify", STOP)
    await _check(session, {20261209: (1, 1, 0), 20261210: (0, 1, 0), 20261227: (1, 0, 0)})


async def test_counts_records_separately_from_units_and_other_operations(
    session: AsyncSession,
) -> None:
    _record(session, "sales_verify", START, units=7)
    _record(session, "sales_verify", START, units=0)
    _record(session, "contacts_verify", START, units=5)
    _record(session, "contacts_search", START, units=9)
    foreign = usage.record(session, operation="sales_verify", units=1)
    foreign.system = "other"
    foreign.created_at = START
    await _check(session, {20261209: (2, 1, 0)})


async def test_waiting_boundaries_use_the_first_pending_answer(world: World) -> None:
    await world.session.execute(text("SET LOCAL TIME ZONE 'America/New_York'"))
    midnight = START + timedelta(days=1)
    moments = (START - TICK, START, midnight - TICK, midnight, STOP - TICK, STOP)
    for number, moment in enumerate(moments):
        lead = await world.lead(f"lead{number}@boundary{number}.example")
        lead.verify_since = moment
        lead.verify_again_at = moment + timedelta(minutes=20)
    await world.lead("plain@plain.example")
    await _check(world.session, {20261209: (0, 0, 2), 20261210: (0, 0, 1), 20261227: (0, 0, 1)})


async def test_current_waits_do_not_multiply_checks_and_disappear_when_cleared(
    world: World,
) -> None:
    moment = START + timedelta(days=5)
    first = await world.lead("first@first.example")
    second = await world.lead("second@second.example")
    first.verify_since = moment
    second.verify_since = moment
    _record(world.session, "sales_verify", moment)
    _record(world.session, "contacts_verify", moment)
    _record(world.session, "contacts_verify", moment)
    assert verify_again.in_window(first)
    assert verify_again.in_window(second)
    await _check(world.session, {20261214: (1, 2, 2)})

    first.verify_since = None
    assert not verify_again.in_window(first)
    await _check(world.session, {20261214: (1, 2, 1)})
