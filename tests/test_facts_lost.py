"""Суточная сводка проверок Hunter на синтетическом журнале PostgreSQL."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from backend.cli.facts_lost import FACTS_LOST_SQL
from backend.features.core import usage, usage_holds
from backend.features.core.domain import Stage
from backend.features.core.models.ops import USAGE_ESTIMATED, USAGE_RESERVED, UsageRecordModel
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from tests.conftest import model_fact

# Сохраняем настоящую запись до установки автофикстуры lost_estimates.
REAL_ESTIMATE = usage_holds.estimate
START = datetime(2026, 12, 1, tzinfo=UTC)
CHANGE = datetime(2026, 12, 16, tzinfo=UTC)
END = datetime(2026, 12, 28, tzinfo=UTC)
TICK = timedelta(microseconds=1)
EMPTY = (0, 0, 0, 0, 0, 0)


async def _rows(session: AsyncSession) -> list[tuple[int, ...]]:
    await session.flush()
    result = await session.execute(text(FACTS_LOST_SQL))
    return [tuple(row) for row in result]


def _calendar(counts: dict[int, tuple[int, ...]]) -> list[tuple[int, ...]]:
    return [(20261200 + day, *counts.get(day, EMPTY)) for day in range(1, 28)]


async def test_real_estimates_on_both_sides_of_utc_midnight(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Отдельная сессия учёта остаётся внутри транзакции тестовой базы.
    factory = async_sessionmaker(bind=await session.connection(), expire_on_commit=False)
    monkeypatch.setattr(usage_holds, "SessionFactory", factory)
    await REAL_ESTIMATE(operation="sales_verify", topic="проверка", units=1, stage=Stage.SALES)
    await REAL_ESTIMATE(operation="contacts_verify", topic="проверка", units=1, stage=Stage.DONORS)
    estimates = (
        await session.scalars(
            select(UsageRecordModel)
            .where(UsageRecordModel.state == USAGE_ESTIMATED)
            .order_by(UsageRecordModel.id)
        )
    ).all()
    assert [(row.operation, row.units) for row in estimates] == [
        ("sales_verify", 1),
        ("contacts_verify", 1),
    ]
    # У estimate время ставит БД. Переносим только время синтетических записей.
    estimates[0].created_at = CHANGE - TICK
    estimates[1].created_at = CHANGE
    await session.execute(text("SET LOCAL TIME ZONE 'Europe/Moscow'"))

    assert await _rows(session) == _calendar({15: (0, 1, 0, 0, 0, 0), 16: (0, 0, 0, 0, 1, 0)})


async def test_period_includes_first_and_last_instants_only(session: AsyncSession) -> None:
    for moment, operation in (
        (START - TICK, "contacts_verify"),
        (START, "sales_verify"),
        (END - TICK, "contacts_verify"),
        (END, "sales_verify"),
    ):
        usage.record(session, operation=operation, units=7).created_at = moment
    await session.execute(text("SET LOCAL TIME ZONE 'America/New_York'"))

    assert await _rows(session) == _calendar({1: (1, 0, 0, 0, 0, 0), 27: (0, 0, 0, 1, 0, 0)})


async def test_counts_rows_and_separates_facts_and_reserves(session: AsyncSession) -> None:
    for operation, facts, reserves in (("sales_verify", 2, 1), ("contacts_verify", 3, 4)):
        for _ in range(facts):
            usage.record(session, operation=operation, units=9).created_at = CHANGE
        for _ in range(reserves):
            row = usage.record(session, operation=operation, units=5)
            row.state = USAGE_RESERVED
            row.created_at = CHANGE

    assert await _rows(session) == _calendar({16: (2, 0, 1, 3, 0, 4)})


async def test_midnight_reserves_belong_to_one_day_only(session: AsyncSession) -> None:
    # Включительная верхняя граница суток посчитает полночь дважды.
    await session.execute(text("SET LOCAL TIME ZONE 'Asia/Kathmandu'"))
    midnight = END - timedelta(days=1)
    for moment in (midnight - TICK, midnight, midnight + TICK):
        row = usage.record(session, operation="contacts_verify", units=2)
        row.created_at = moment
        row.state = USAGE_RESERVED
    assert await _rows(session) == _calendar({26: (0, 0, 0, 0, 0, 1), 27: (0, 0, 0, 0, 0, 2)})


async def test_zero_units_still_count_in_each_state(session: AsyncSession) -> None:
    # Фильтр units > 0 или сумма единиц вместо числа записей обнулит эти показатели.
    for operation in ("sales_verify", "contacts_verify"):
        for state in ("fact", USAGE_ESTIMATED, USAGE_RESERVED):
            row = usage.record(session, operation=operation, units=0)
            row.created_at = CHANGE
            row.state = state
    assert await _rows(session) == _calendar({16: (1, 1, 1, 1, 1, 1)})


async def test_excludes_other_operations_and_systems(session: AsyncSession) -> None:
    for operation in ("contacts_search", "serp_search", "sales_serp"):
        row = usage.record(session, operation=operation, units=1)
        row.created_at = CHANGE
        row.state = USAGE_ESTIMATED
    model_fact(session, operation="site_judge", tokens=100).created_at = CHANGE
    for operation in ("sales_verify", "contacts_verify"):
        foreign = usage.record(session, operation=operation, units=1)
        foreign.system = "other-system"
        foreign.created_at = CHANGE

    assert await _rows(session) == _calendar({})


async def test_empty_days_are_present_in_order(session: AsyncSession) -> None:
    assert await _rows(session) == _calendar({})


async def test_every_value_is_an_integer(session: AsyncSession) -> None:
    usage.record(session, operation="sales_verify", units=1).created_at = START
    rows = await _rows(session)

    assert len(rows) == 27
    assert all(len(row) == 7 for row in rows)
    assert all(type(value) is int for row in rows for value in row)
