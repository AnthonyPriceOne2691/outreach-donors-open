"""Строка 33. Сверка Q с экспортом и независимыми итогами на синтетических данных.

Оба чтения выполняются на одном соединении с неизменными временными таблицами.
Каждое чтение открывает собственный снимок только для чтения.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime

import pytest
from backend.features.sales import kpi_export, reply_kind
from backend.features.sales.kpi_totals import Q
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

CATEGORIES = ("segment_judge", "first_letter", "followup", "classifier", "agent")
AT = datetime(2026, 12, 15, tzinfo=UTC)
EMPTY = (0, 10)
ONE = (1, 9)


def test_query_kinds_match_model_kinds() -> None:
    values = Q.split("model_parse->>'kind' IN (", 1)[1].split(")", 1)[0]
    kinds = [item.strip("'") for item in values.split(",")]
    assert len(kinds) == len(set(kinds)) == 7
    assert set(kinds) == reply_kind.MODEL_KINDS


@pytest.fixture
async def reader(session: AsyncSession) -> AsyncIterator[AsyncSession]:
    """Копируем только структуру таблиц штатного тестового стенда."""
    bind = session.bind
    assert bind is not None
    engine = bind.engine if isinstance(bind, AsyncConnection) else bind
    tables = (
        "sales_segment_verdicts",
        "domains",
        "campaigns",
        "messages",
        "replies",
        "agent_settings",
        "agent_drafts",
    )
    async with engine.connect() as connection:
        try:
            async with connection.begin():
                for name in tables:
                    await connection.execute(
                        text(f"CREATE TEMP TABLE {name} AS TABLE public.{name} WITH NO DATA")
                    )
                await connection.execute(text("SET search_path TO pg_temp, pg_catalog, public"))
                await connection.execute(
                    text(
                        "INSERT INTO pg_temp.campaigns (id, stage) "
                        "VALUES (1, 'sales'), (2, 'donors')"
                    )
                )
                await connection.execute(
                    text(
                        "INSERT INTO pg_temp.agent_settings (id, stage) "
                        "VALUES (1, 'sales'), (2, 'donors')"
                    )
                )
            async with AsyncSession(bind=connection, expire_on_commit=False) as local:
                yield local
        finally:
            await connection.invalidate()


async def _check(reader: AsyncSession, expected: list[tuple[int, int]]) -> None:
    assert len(expected) == 5
    async with kpi_export.snapshot(reader) as active:
        result = await active.execute(text(Q))
        assert list(result.keys()) == ["code", "total", "shortage"]
        actual = [tuple(row) for row in result]
    samples = await kpi_export.read_samples(reader)
    categories = json.loads(kpi_export.export_json(samples))["categories"]
    assert [entry["code"] for entry in categories] == list(CATEGORIES)
    exported = [
        (code, entry["total"], entry["shortage"]) for code, entry in enumerate(categories, start=1)
    ]
    reference = [(code, *pair) for code, pair in enumerate(expected, start=1)]
    assert actual == exported
    assert actual == reference
    assert exported == reference
    assert not reader.in_transaction()


async def _populate(reader: AsyncSession, size: int, at: datetime) -> None:
    """По size самостоятельных результатов для каждого кода с одинаковым временем."""
    statements = (
        """INSERT INTO pg_temp.sales_segment_verdicts (id, verdict, created_at)
           SELECT i, 'accept', :at FROM generate_series(1, CAST(:n AS integer)) AS g(i)""",
        """INSERT INTO pg_temp.messages (id, campaign_id, step, sent_at)
           SELECT i, 1, 0, :at FROM generate_series(1, CAST(:n AS integer)) AS g(i)""",
        """INSERT INTO pg_temp.messages (id, campaign_id, step, sent_at)
           SELECT 100 + i, 1, 1 + i % 2, :at
           FROM generate_series(1, CAST(:n AS integer)) AS g(i)""",
        """INSERT INTO pg_temp.replies (id, model_parse, created_at)
           SELECT i, jsonb_build_object('stage', 'sales', 'kind', 'question'), :at
           FROM generate_series(1, CAST(:n AS integer)) AS g(i)""",
        """INSERT INTO pg_temp.agent_drafts (id, settings_id, reply_id, status, created_at)
           SELECT i, 1, i, 'drafted', :at
           FROM generate_series(1, CAST(:n AS integer)) AS g(i)""",
    )
    async with reader.begin():
        for statement in statements:
            await reader.execute(text(statement), {"n": size, "at": at})


@pytest.mark.parametrize(("size", "shortage"), [(0, 10), (9, 1), (10, 0), (11, 0)])
async def test_totals_and_shortage(reader: AsyncSession, size: int, shortage: int) -> None:
    await _populate(reader, size, AT)
    await _check(reader, [(size, shortage)] * 5)


@pytest.mark.parametrize(
    ("at", "expected"),
    [
        (datetime(2026, 11, 30, 23, 59, 59, 999999, tzinfo=UTC), [EMPTY] * 5),
        (datetime(2026, 12, 1, tzinfo=UTC), [ONE, ONE, ONE, ONE, EMPTY]),
        (datetime(2026, 12, 9, 23, 59, 59, 999999, tzinfo=UTC), [ONE, ONE, ONE, ONE, EMPTY]),
        (datetime(2026, 12, 10, tzinfo=UTC), [ONE] * 5),
        (datetime(2026, 12, 27, 23, 59, 59, 999999, tzinfo=UTC), [ONE] * 5),
        (datetime(2026, 12, 28, tzinfo=UTC), [EMPTY] * 5),
    ],
    ids=["before-start", "start", "before-agent", "agent-start", "before-stop", "stop"],
)
async def test_utc_boundaries(
    reader: AsyncSession,
    at: datetime,
    expected: list[tuple[int, int]],
) -> None:
    await _populate(reader, 1, at)
    await _check(reader, expected)


async def test_negative_letter_step_is_excluded(reader: AsyncSession) -> None:
    """Отрицательный шаг не должен увеличивать ни одну категорию писем."""
    await _populate(reader, 1, AT)
    await _check(reader, [ONE] * 5)
    async with reader.begin():
        await reader.execute(
            text(
                "INSERT INTO pg_temp.messages (id, campaign_id, step, sent_at, answers_reply_id) "
                "VALUES (200, 1, -1, :at, NULL)"
            ),
            {"at": AT},
        )
    await _check(reader, [ONE] * 5)


@pytest.mark.parametrize("zone", ["Pacific/Kiritimati", "America/Los_Angeles"])
@pytest.mark.parametrize(
    ("at", "expected"),
    [
        (datetime(2026, 11, 30, 23, 59, 59, 999999, tzinfo=UTC), [EMPTY] * 5),
        (datetime(2026, 12, 1, tzinfo=UTC), [ONE, ONE, ONE, ONE, EMPTY]),
        (datetime(2026, 12, 27, 23, 59, 59, 999999, tzinfo=UTC), [ONE] * 5),
        (datetime(2026, 12, 28, tzinfo=UTC), [EMPTY] * 5),
    ],
    ids=["before-start", "start", "before-stop", "stop"],
)
async def test_utc_boundaries_in_non_utc_session(
    reader: AsyncSession,
    zone: str,
    at: datetime,
    expected: list[tuple[int, int]],
) -> None:
    """Смена пояса сессии не сдвигает начало и конец периода UTC."""
    async with reader.begin():
        await reader.execute(text("SELECT set_config('TimeZone', :zone, false)"), {"zone": zone})
    await _populate(reader, 1, at)
    async with reader.begin():
        assert await reader.scalar(text("SHOW TIME ZONE")) == zone
    await _check(reader, expected)


async def test_distinct_category_totals_and_all_reply_kinds(reader: AsyncSession) -> None:
    statements = (
        """INSERT INTO pg_temp.sales_segment_verdicts (id, verdict, created_at) VALUES
           (1, 'accept', :at), (2, 'review', :at), (3, 'reject', :at)""",
        """INSERT INTO pg_temp.messages (id, campaign_id, step, sent_at) VALUES
           (1, 1, 0, :at), (2, 1, 1, :at), (3, 1, 2, :at)""",
        """INSERT INTO pg_temp.replies (id, model_parse, created_at)
           SELECT i, jsonb_build_object('stage', 'sales', 'kind', kind), :at
           FROM unnest(CAST(:kinds AS text[])) WITH ORDINALITY AS g(kind, i)""",
        """INSERT INTO pg_temp.agent_drafts
           (id, settings_id, reply_id, status, decided_by, created_at) VALUES
           (1, 1, 1, 'drafted', NULL, :at),
           (2, 1, 2, 'sent', 'autopilot', :at),
           (3, 1, 3, 'rejected', 'operator', :at),
           (4, 1, 4, 'escalated', NULL, :at)""",
    )
    async with reader.begin():
        for statement in statements:
            await reader.execute(
                text(statement),
                {"at": AT, "kinds": sorted(reply_kind.MODEL_KINDS)},
            )
    await _check(reader, [(3, 7), (1, 9), (2, 8), (7, 3), (4, 6)])


async def test_excluded_rows_do_not_contribute(reader: AsyncSession) -> None:
    statements = (
        """INSERT INTO pg_temp.sales_segment_verdicts (id, verdict, created_at) VALUES
           (1, 'pending', :at), (2, 'would_reject', :at)""",
        """INSERT INTO pg_temp.messages
           (id, campaign_id, step, sent_at, answers_reply_id) VALUES
           (1, 2, 0, :at, NULL), (2, 2, 1, :at, NULL),
           (3, 1, 0, NULL, NULL), (4, 1, 2, NULL, NULL),
           (5, 1, 3, :at, NULL), (6, 1, 1, :at, 1), (7, 1, 0, :at, 2)""",
        """INSERT INTO pg_temp.replies (id, model_parse, created_at) VALUES
           (1, jsonb_build_object('stage', 'donors', 'kind', 'question'), :at),
           (2, jsonb_build_object('stage', 'sales', 'kind', 'parse_failed'), :at),
           (3, jsonb_build_object('stage', 'sales', 'kind', 'unknown'), :at),
           (4, NULL, :at)""",
        """INSERT INTO pg_temp.agent_drafts
           (id, settings_id, reply_id, status, decided_by, created_at) VALUES
           (1, 1, 1, 'sent', 'operator', :at),
           (2, 1, 2, 'sent', NULL, :at),
           (3, 2, 3, 'drafted', NULL, :at),
           (4, 2, 4, 'sent', 'autopilot', :at)""",
    )
    async with reader.begin():
        for statement in statements:
            await reader.execute(text(statement), {"at": AT})
    await _check(reader, [EMPTY] * 5)


async def test_duplicate_result_ids_count_once_per_category(reader: AsyncSession) -> None:
    await _populate(reader, 9, AT)
    async with reader.begin():
        await reader.execute(
            text(
                "INSERT INTO pg_temp.sales_segment_verdicts "
                "SELECT * FROM pg_temp.sales_segment_verdicts WHERE id = 1"
            )
        )
    await _check(reader, [(9, 1)] * 5)
