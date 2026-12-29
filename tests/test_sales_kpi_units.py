"""Строка 56. Независимый подсчёт единиц Продаж на синтетических событиях."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime

import pytest
from backend.features.sales import kpi_units
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

NOW = datetime(2027, 3, 10, tzinfo=UTC)
AT = datetime(2027, 1, 15, tzinfo=UTC)
MONTH = "2027-01"
ZERO = kpi_units.MonthlyUnits(sites=0, letters=0, replies=0, agent_drafts=0)


@pytest.fixture
async def reader(session: AsyncSession) -> AsyncIterator[AsyncSession]:
    """Изолируем все источники запроса на одном соединении тестовой базы."""
    bind = session.bind
    assert bind is not None
    engine = bind.engine if isinstance(bind, AsyncConnection) else bind
    tables = (
        "sales_segment_verdicts",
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
                    text("INSERT INTO pg_temp.agent_settings (id, stage) VALUES (1, 'sales')")
                )
            async with AsyncSession(bind=connection, expire_on_commit=False) as local:
                yield local
        finally:
            await connection.invalidate()


async def _seed(reader: AsyncSession, statements: tuple[str, ...]) -> None:
    async with reader.begin():
        for statement in statements:
            await reader.execute(text(statement), {"at": AT})


async def test_thirty_events_counted_by_hand(reader: AsyncSession) -> None:
    """12 оценок, 6 первых писем, 5 добивок, 5 ответов и 2 черновика."""
    statements = (
        """INSERT INTO pg_temp.sales_segment_verdicts (id, domain_id, verdict, created_at)
           SELECT i, i, 'accept', :at FROM generate_series(1, 10) AS g(i)""",
        """INSERT INTO pg_temp.sales_segment_verdicts (id, domain_id, verdict, created_at)
           VALUES (11, 1, 'review', :at), (12, 2, 'reject', :at)""",
        """INSERT INTO pg_temp.messages (id, campaign_id, step, sent_at)
           SELECT i, 1, 0, :at FROM generate_series(1, 6) AS g(i)""",
        """INSERT INTO pg_temp.messages (id, campaign_id, step, sent_at) VALUES
           (7, 1, 1, :at), (8, 1, 1, :at), (9, 1, 1, :at),
           (10, 1, 2, :at), (11, 1, 2, :at)""",
        """INSERT INTO pg_temp.replies (id, model_parse, created_at)
           SELECT i, jsonb_build_object('stage', 'sales', 'kind', 'question'), :at
           FROM generate_series(1, 5) AS g(i)""",
        """INSERT INTO pg_temp.agent_drafts (id, settings_id, reply_id, status, created_at)
           VALUES (1, 1, 1, 'drafted', :at), (2, 1, 2, 'rejected', :at)""",
    )
    await _seed(reader, statements)
    actual = await kpi_units.read_units(reader, MONTH, now=NOW)
    assert actual == kpi_units.MonthlyUnits(sites=12, letters=11, replies=5, agent_drafts=2)
    assert not reader.in_transaction()
    assert await kpi_units.read_units(reader, "2027-02", now=NOW) == ZERO


async def test_duplicate_ids_and_new_site_verdict(reader: AsyncSession) -> None:
    statements = (
        """INSERT INTO pg_temp.sales_segment_verdicts (id, domain_id, verdict, created_at)
           VALUES (1, 7, 'accept', :at), (1, 7, 'accept', :at), (2, 7, 'review', :at)""",
        """INSERT INTO pg_temp.messages (id, campaign_id, step, sent_at)
           VALUES (1, 1, 0, :at), (1, 1, 0, :at), (2, 1, 2, :at), (2, 1, 2, :at)""",
        """INSERT INTO pg_temp.replies (id, model_parse, created_at)
           SELECT 1, jsonb_build_object('stage', 'sales', 'kind', 'referral'), :at
           FROM generate_series(1, 2)""",
    )
    await _seed(reader, statements)
    actual = await kpi_units.read_units(reader, MONTH, now=NOW)
    assert actual == kpi_units.MonthlyUnits(sites=2, letters=2, replies=1, agent_drafts=0)


async def test_excluded_events_and_separate_drafts(reader: AsyncSession) -> None:
    statements = (
        """INSERT INTO pg_temp.sales_segment_verdicts (id, verdict, created_at)
           VALUES (1, 'pending', :at), (2, 'would_reject', :at)""",
        """INSERT INTO pg_temp.messages
           (id, campaign_id, step, sent_at, answers_reply_id) VALUES
           (1, 1, 0, NULL, NULL), (2, 1, 1, NULL, NULL),
           (3, 2, 0, :at, NULL), (4, 2, 2, :at, NULL),
           (5, 1, 0, :at, 1), (6, 1, 1, :at, 2), (7, 1, 3, :at, NULL)""",
        """INSERT INTO pg_temp.replies (id, model_parse, created_at) VALUES
           (1, NULL, :at),
           (2, jsonb_build_object('stage', 'sales', 'kind', 'parse_failed'), :at),
           (3, jsonb_build_object('stage', 'donors', 'kind', 'question'), :at)""",
        """INSERT INTO pg_temp.agent_drafts (id, settings_id, reply_id, status, created_at)
           VALUES (1, 1, 1, 'drafted', :at)""",
    )
    await _seed(reader, statements)
    actual = await kpi_units.read_units(reader, MONTH, now=NOW)
    assert actual == kpi_units.MonthlyUnits(sites=0, letters=0, replies=0, agent_drafts=1)


async def test_moscow_month_boundaries(reader: AsyncSession) -> None:
    async with reader.begin():
        await reader.execute(
            text(
                """INSERT INTO pg_temp.messages (id, campaign_id, step, sent_at) VALUES
                   (1, 1, 0, '2026-12-31 20:59:59+00'),
                   (2, 1, 0, '2026-12-31 21:00:00+00'),
                   (3, 1, 1, '2027-01-31 20:59:59+00'),
                   (4, 1, 2, '2027-01-31 21:00:00+00'),
                   (5, 1, 0, '2027-01-31 21:30:00+00')"""
            )
        )
    assert (await kpi_units.read_units(reader, "2026-12", now=NOW)).letters == 1
    assert (await kpi_units.read_units(reader, MONTH, now=NOW)).letters == 2
    assert (await kpi_units.read_units(reader, "2027-02", now=NOW)).letters == 2


async def test_empty_month_and_invalid_period(reader: AsyncSession) -> None:
    assert await kpi_units.read_units(reader, MONTH, now=NOW) == ZERO
    with pytest.raises(ValueError, match="Будущий месяц"):
        await kpi_units.read_units(reader, "2027-04", now=NOW)
    with pytest.raises(ValueError, match="ГГГГ-ММ"):
        await kpi_units.read_units(reader, "2027-13", now=NOW)
    assert not reader.in_transaction()
