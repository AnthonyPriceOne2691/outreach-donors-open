"""Недельная сводка фактов судьи на синтетических записях PostgreSQL."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from backend.cli.facts_judge import SELECT
from backend.features.crawl.judge_facts import VERDICTS
from backend.features.crawl.judge_normalize import normalize_copy
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from tests.test_judge_legacy_copy import _examples, _make_copy, _snapshot


async def test_missing_count_matches_normalize_copy(session: AsyncSession) -> None:
    """Сверка с принятой нормализацией на копии без неоднозначных записей."""
    await _make_copy(session)
    before = await _snapshot(session, original=True)
    assert before == await _snapshot(session)
    rows = (await session.execute(text(SELECT))).tuples().all()
    assert rows == [(20260907, 0, 6), (20260907, 1, 2), (20260907, 2, 1)]
    assert await _snapshot(session, original=True) == before
    assert await _snapshot(session) == before
    missing = sum(count for _, code, count in rows if code == 1)
    assert missing == await normalize_copy(session) == 2
    assert await normalize_copy(session) == 0
    assert await _snapshot(session, original=True) == before


async def test_reasons_and_utc_week_boundary(session: AsyncSession) -> None:
    """Переход недели определяется по UTC независимо от часового пояса сессии."""
    monday = datetime(2026, 12, 28, tzinfo=UTC)
    await session.execute(text("SET LOCAL TIME ZONE 'Europe/Moscow'"))
    examples = _examples()
    bodies: tuple[Any, ...] = (
        {},
        {"verdict": ""},
        ["verdict"],
        None,
        {"verdict": None},
        {"verdict": "unknown"},
    )
    for index, (row, body) in enumerate(zip(examples, bodies, strict=True)):
        row.facts = body
        row.updated_at = monday - timedelta(microseconds=1) if index < 3 else monday
    session.add_all(examples)
    await session.flush()
    before = await _snapshot(session, original=True)
    rows = (await session.execute(text(SELECT))).tuples().all()
    assert rows == [
        (20261221, 0, 3),
        (20261221, 1, 1),
        (20261221, 2, 1),
        (20261221, 3, 1),
        (20261228, 0, 3),
        (20261228, 3, 1),
        (20261228, 4, 2),
    ]
    assert await _snapshot(session, original=True) == before


async def test_known_verdicts_only_contribute_to_total(session: AsyncSession) -> None:
    examples = _examples()
    for index, row in enumerate(examples):
        row.facts = {"verdict": VERDICTS[index % len(VERDICTS)]}
    session.add_all(examples)
    await session.flush()
    rows = (await session.execute(text(SELECT))).tuples().all()
    assert rows == [(20260907, 0, 6)]


async def test_only_integers_in_result(session: AsyncSession) -> None:
    await _make_copy(session)
    rows = (await session.execute(text(SELECT))).all()
    assert rows
    for row in rows:
        assert len(row) == 3
        assert all(type(value) is int for value in row)
