"""Строка 33. Проверка числового указателя на временных таблицах PostgreSQL.

Полный набор проверяет девять числовых полей и координаты готовых экранов.
Дополнительные наборы проверяют порядок выборки и запаса при разном числе
результатов, совпадении времени, дублях и на границах периода UTC.
Эталон — read_samples без исключений. Оба чтения используют одно соединение
и неизменные синтетические данные в отдельных снимках только для чтения.
"""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import pytest
from backend.features.sales import kpi_export
from backend.features.sales.kpi_index import Q
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

TABLES = (
    "sales_segment_verdicts",
    "sales_segment_candidates",
    "domains",
    "campaigns",
    "messages",
    "replies",
    "agent_settings",
    "agent_drafts",
)
KINDS = (
    "wants_to_talk",
    "question",
    "interested",
    "referral",
    "not_interested",
    "not_now",
    "unsubscribe",
)
DRAW = (*range(2, 21, 2), *range(1, 21, 2))


@pytest.fixture
async def index_reader(session: AsyncSession) -> AsyncIterator[AsyncSession]:
    bind = session.bind
    assert bind is not None
    engine = bind.engine if isinstance(bind, AsyncConnection) else bind
    async with engine.connect() as connection:
        try:
            async with connection.begin():
                for name in TABLES:
                    await connection.execute(
                        text(f"CREATE TEMP TABLE {name} AS TABLE public.{name} WITH NO DATA")
                    )
                await connection.execute(text("SET search_path TO pg_temp, pg_catalog, public"))
                await connection.execute(text("SET TIME ZONE 'Asia/Tokyo'"))
            async with AsyncSession(bind=connection, expire_on_commit=False) as local:
                yield local
        finally:
            await connection.invalidate()


async def _seed(reader: AsyncSession) -> None:
    statements = (
        "INSERT INTO pg_temp.campaigns (id, stage) VALUES (1, 'sales')",
        "INSERT INTO pg_temp.agent_settings (id, stage) VALUES (1, 'sales')",
        """INSERT INTO pg_temp.domains (id, host)
           SELECT i, 'site-' || i || '.example' FROM generate_series(1, 70) g(i)""",
        """INSERT INTO pg_temp.sales_segment_candidates (id, run_id, domain_id, hypothesis_id)
           SELECT 1000 + i * 3, 80, i, 7 FROM generate_series(1, 68) g(i)""",
        """INSERT INTO pg_temp.sales_segment_candidates (id, run_id, domain_id, hypothesis_id)
           VALUES (1, 70, 50, 7), (2, 90, 50, 8), (3, 90, 69, 8)""",
        """INSERT INTO pg_temp.sales_segment_verdicts
           (id, domain_id, hypothesis_id, verdict, created_at)
           SELECT i, i + 49, 7, (ARRAY['accept', 'review', 'reject'])[1 + (i - 1) % 3],
                  TIMESTAMPTZ '2026-12-27 23:30+00'
           FROM generate_series(20, 1, -1) g(i)""",
        """INSERT INTO pg_temp.sales_segment_verdicts
           SELECT * FROM pg_temp.sales_segment_verdicts WHERE id = 1""",
        """INSERT INTO pg_temp.messages (id, campaign_id, thread_id, step, sent_at)
           SELECT i, 1, 200 + i, 0, TIMESTAMPTZ '2026-12-01 00:00+00'
           FROM generate_series(20, 1, -1) g(i)""",
        """INSERT INTO pg_temp.messages (id, campaign_id, thread_id, step, sent_at)
           SELECT 100 + i, 1, 300 + i, 1 + i % 2, TIMESTAMPTZ '2026-12-15 12:00+00'
           FROM generate_series(20, 1, -1) g(i)""",
        """INSERT INTO pg_temp.replies (id, thread_id, model_parse, created_at)
           SELECT i, 400 + i,
                  jsonb_build_object('stage', 'sales', 'kind',
                                     (CAST(:kinds AS text[]))[1 + (i - 1) % 7]),
                  TIMESTAMPTZ '2026-12-16 12:00+00'
           FROM generate_series(20, 1, -1) g(i)""",
        """INSERT INTO pg_temp.agent_drafts
           (id, settings_id, reply_id, status, created_at)
           SELECT 500 + i, 1, i, 'drafted', TIMESTAMPTZ '2026-12-10 00:00+00'
           FROM generate_series(20, 1, -1) g(i)""",
    )
    async with reader.begin():
        for statement in statements:
            await reader.execute(text(statement), {"kinds": list(KINDS)})


def _expected(code: int, place: int, i: int) -> tuple[int, ...]:
    if code == 1:
        run = 80 if i < 20 else 0
        page, line = divmod(i + 48, 50)
        coordinates = (page + 1, line + 1) if run else (0, 0)
        return (code, place, i, 20261227, run, *coordinates, -1, 1 + (i - 1) % 3)
    if code == 2:
        return (code, place, i, 20261201, 200 + i, 0, 0, 0, 0)
    if code == 3:
        return (code, place, 100 + i, 20261215, 300 + i, 0, 0, 1 + i % 2, 0)
    if code == 4:
        return (code, place, i, 20261216, 400 + i, 0, 0, -1, 1 + (i - 1) % 7)
    assert code == 5
    return (code, place, 500 + i, 20261210, 400 + i, 0, 0, -1, 0)


async def test_full_samples_and_coordinates(index_reader: AsyncSession) -> None:
    await _seed(index_reader)
    async with kpi_export.snapshot(index_reader) as active:
        result = await active.execute(text(Q))
        actual = [tuple(row) for row in result]
    expected = [
        _expected(code, place, i) for code in range(1, 6) for place, i in enumerate(DRAW, start=1)
    ]
    assert len(actual) == 100
    assert all(len(row) == 9 for row in actual)
    assert all(
        isinstance(value, int) and not isinstance(value, bool) for row in actual for value in row
    )
    assert actual == expected
    samples = await kpi_export.read_samples(index_reader)
    for code, group in enumerate(kpi_export.Group, start=1):
        sample = samples[group]
        assert sample.available == 20
        assert len(sample.primary) == len(sample.reserve) == 10
        rows = [row for row in actual if row[0] == code]
        assert [row[2] for row in rows[:10]] == [item.result_id for item in sample.primary]
        assert [row[2] for row in rows[10:]] == [item.result_id for item in sample.reserve]
    assert not index_reader.in_transaction()


async def _seed_times(reader: AsyncSession, times: list[datetime]) -> None:
    """Одинаковые моменты для пяти категорий с раздельными номерами писем."""
    statements = (
        "INSERT INTO pg_temp.campaigns (id, stage) VALUES (1, 'sales')",
        "INSERT INTO pg_temp.agent_settings (id, stage) VALUES (1, 'sales')",
        """CREATE TEMP TABLE index_events AS
           SELECT CAST(i AS integer) AS id, event_at
           FROM unnest(CAST(:times AS timestamptz[])) WITH ORDINALITY AS t(event_at, i)""",
        """INSERT INTO pg_temp.sales_segment_verdicts (id, verdict, created_at)
           SELECT id, 'accept', event_at FROM pg_temp.index_events ORDER BY id DESC""",
        """INSERT INTO pg_temp.messages (id, campaign_id, thread_id, step, sent_at)
           SELECT id, 1, id, 0, event_at FROM pg_temp.index_events ORDER BY id DESC""",
        """INSERT INTO pg_temp.messages (id, campaign_id, thread_id, step, sent_at)
           SELECT 1000 + id, 1, id, 1 + id % 2, event_at
           FROM pg_temp.index_events ORDER BY id DESC""",
        """INSERT INTO pg_temp.replies (id, thread_id, model_parse, created_at)
           SELECT id, id, jsonb_build_object('stage', 'sales', 'kind', 'question'), event_at
           FROM pg_temp.index_events ORDER BY id DESC""",
        """INSERT INTO pg_temp.agent_drafts (id, settings_id, reply_id, status, created_at)
           SELECT id, 1, id, 'drafted', event_at FROM pg_temp.index_events ORDER BY id DESC""",
    )
    async with reader.begin():
        for statement in statements:
            await reader.execute(text(statement), {"times": times})


async def _compare_samples(reader: AsyncSession, counts: list[int]) -> list[tuple[int, ...]]:
    """Сверяем упорядоченные строки целиком по ключу, месту и дате без пересортировки."""
    async with kpi_export.snapshot(reader) as active:
        result = await active.execute(text(Q))
        rows = [tuple(row) for row in result]
    samples = await kpi_export.read_samples(reader)
    assert [samples[group].available for group in kpi_export.Group] == counts
    expected = []
    for code, group in enumerate(kpi_export.Group, start=1):
        sample = samples[group]
        primary = {item.result_id for item in sample.primary}
        reserve = {item.result_id for item in sample.reserve}
        assert primary.isdisjoint(reserve)
        assert len(primary) == len(sample.primary) == min(10, sample.available)
        assert len(reserve) == len(sample.reserve) == min(10, max(0, sample.available - 10))
        for start, items in ((1, sample.primary), (11, sample.reserve)):
            for place, item in enumerate(items, start=start):
                day = int(item.at.astimezone(UTC).strftime("%Y%m%d"))
                expected.append((code, place, item.result_id, day))
    assert [row[:4] for row in rows] == expected
    assert not reader.in_transaction()
    return rows


@pytest.mark.parametrize("size", [0, 3, 9, 10, 11, 25, 500])
async def test_index_matches_export_for_each_size(index_reader: AsyncSession, size: int) -> None:
    at = datetime(2026, 12, 15, tzinfo=UTC)
    await _seed_times(index_reader, [at] * size)
    rows = await _compare_samples(index_reader, [size] * 5)
    assert len(rows) == 5 * min(size, 20)


async def test_reserve_stride_two_after_primary_of_39(index_reader: AsyncSession) -> None:
    """Из 39 берём каждую третью запись, затем каждую вторую из оставшихся 29."""
    await _seed_times(index_reader, [datetime(2026, 12, 15, tzinfo=UTC)] * 39)
    rows = await _compare_samples(index_reader, [39] * 5)
    for code in range(1, 6):
        offset = 1000 if code == 3 else 0
        group = [row for row in rows if row[0] == code]
        assert [row[1] for row in group] == list(range(1, 21))
        primary = [row[2] - offset for row in group[:10]]
        reserve = [row[2] - offset for row in group[10:]]
        assert primary == [3, 6, 9, 12, 15, 18, 21, 24, 27, 30]
        assert reserve == [2, 5, 8, 11, 14, 17, 20, 23, 26, 29]
        assert set(primary).isdisjoint(reserve)


async def test_time_precedes_id_and_reserve_uses_remainder(index_reader: AsyncSession) -> None:
    at = datetime(2026, 12, 20, tzinfo=UTC)
    times = [at - timedelta(seconds=i // 3) for i in range(500)]
    await _seed_times(index_reader, times)
    await _compare_samples(index_reader, [500] * 5)


async def test_duplicate_id_keeps_earliest_result(index_reader: AsyncSession) -> None:
    await _seed_times(index_reader, [datetime(2026, 12, 15, tzinfo=UTC)] * 11)
    async with index_reader.begin():
        await index_reader.execute(
            text(
                "INSERT INTO pg_temp.sales_segment_verdicts (id, verdict, created_at) "
                "VALUES (11, 'review', TIMESTAMPTZ '2026-12-12 00:00+00')"
            )
        )
    rows = await _compare_samples(index_reader, [11] * 5)
    assert rows[0] == (1, 1, 11, 20261212, 0, 0, 0, -1, 2)
    assert [row[2] for row in rows if row[0] == 1] == [11, *range(1, 11)]


async def test_index_utc_boundaries_and_agent_start(index_reader: AsyncSession) -> None:
    start = datetime(2026, 12, 1, tzinfo=UTC)
    agent = datetime(2026, 12, 10, tzinfo=UTC)
    stop = datetime(2026, 12, 28, tzinfo=UTC)
    tick = timedelta(microseconds=1)
    times = [stop, agent - tick, start, stop - tick, start - tick, agent]
    await _seed_times(index_reader, times)
    rows = await _compare_samples(index_reader, [4, 4, 4, 4, 2])
    for code in range(1, 5):
        days = [row[3] for row in rows if row[0] == code]
        assert days == [20261201, 20261209, 20261210, 20261227]
    agents = [(row[2], row[3]) for row in rows if row[0] == 5]
    assert agents == [(6, 20261210), (4, 20261227)]


async def test_later_run_of_other_hypothesis_preserves_coordinates(
    index_reader: AsyncSession,
) -> None:
    """Новый прогон того же домена по чужой гипотезе не меняет указатель."""
    await _seed(index_reader)
    before = await _compare_samples(index_reader, [20] * 5)
    sites = {row[2]: row[4:7] for row in before if row[0] == 1}
    assert sites[2] == (80, 2, 1)
    async with index_reader.begin():
        await index_reader.execute(
            text(
                """INSERT INTO pg_temp.sales_segment_candidates
                   (id, run_id, domain_id, hypothesis_id)
                   VALUES (8001, 100, 1, 9), (8002, 100, 51, 9)"""
            )
        )
    after = await _compare_samples(index_reader, [20] * 5)
    updated = {row[2]: row[4:7] for row in after if row[0] == 1}
    assert updated[2] == (80, 2, 1)
    assert after == before


async def test_site_page_boundary_latest_run_and_missing_run(index_reader: AsyncSession) -> None:
    await _seed(index_reader)
    async with index_reader.begin():
        await index_reader.execute(
            text("UPDATE pg_temp.sales_segment_candidates SET id = 9000 WHERE run_id = 70")
        )
    rows = await _compare_samples(index_reader, [20] * 5)
    sites = {row[2]: row[4:7] for row in rows if row[0] == 1}
    assert sites[1] == (80, 1, 50)
    assert sites[2] == (80, 2, 1)
    assert sites[20] == (0, 0, 0)


async def test_export_never_reads_or_emits_correspondence(
    index_reader: AsyncSession,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    await _seed(index_reader)
    markers = (
        "LETTER_CANARY",
        "SUBJECT_CANARY",
        "REPLY_CANARY",
        "DRAFT_CANARY",
        "SIGNATURE_CANARY",
        "ADDRESS_CANARY",
        "PHONE_CANARY",
        "SITE_CANARY",
        "PARSE_CANARY",
        "2025550198",
    )
    async with index_reader.begin():
        await index_reader.execute(
            text(
                "UPDATE pg_temp.messages SET subject = 'SUBJECT_CANARY', "
                "body = 'LETTER_CANARY ADDRESS_CANARY@site.example PHONE_CANARY +12025550198'"
            )
        )
        await index_reader.execute(
            text(
                "UPDATE pg_temp.replies SET raw_body = 'REPLY_CANARY', "
                "model_parse = model_parse || jsonb_build_object('extra', 'PARSE_CANARY')"
            )
        )
        await index_reader.execute(
            text(
                "UPDATE pg_temp.agent_drafts SET body = 'DRAFT_CANARY', "
                "final_body = 'SIGNATURE_CANARY'"
            )
        )
        await index_reader.execute(text("UPDATE pg_temp.domains SET host = 'SITE_CANARY'"))
    capsys.readouterr()
    caplog.set_level(logging.DEBUG)
    caplog.clear()
    args = (index_reader, frozenset(), kpi_export.DEFAULT_PERIOD)
    assert await kpi_export._write_export(*args) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    assert all(marker not in captured.out + captured.err + caplog.text for marker in markers)
    payload = json.loads(captured.out)
    assert set(payload) == {"period", "categories"}
    assert payload["period"] == {"from": "2026-12-01", "to": "2026-12-27"}
    categories = payload["categories"]
    assert [entry["code"] for entry in categories] == [group.value for group in kpi_export.Group]
    index_rows = await _compare_samples(index_reader, [20] * 5)
    exported = []
    for code, entry in enumerate(categories, start=1):
        assert set(entry) == {"code", "total", "step", "shortage", "items", "reserve"}
        assert (entry["total"], entry["step"], entry["shortage"]) == (20, 2, 0)
        assert len(entry["items"]) == len(entry["reserve"]) == 10
        items = entry["items"] + entry["reserve"]
        for place, (item, i) in enumerate(zip(items, DRAW, strict=True), start=1):
            expected = _expected(code, place, i)
            assert set(item) == {"result_id", "date", "verdict", "kind", "issues"}
            assert item["result_id"] == expected[2]
            assert item["date"].replace("-", "") == str(expected[3])
            verdicts = ("accept", "review", "reject")
            assert item["verdict"] == (verdicts[expected[8] - 1] if code == 1 else None)
            assert item["kind"] == (KINDS[expected[8] - 1] if code == 4 else None)
            assert item["issues"] == (["not_sent"] if code == 5 else [])
            day = int(item["date"].replace("-", ""))
            exported.append((code, place, item["result_id"], day))
    assert exported == [row[:4] for row in index_rows]
    assert not index_reader.in_transaction()

    async with index_reader.begin():
        await index_reader.execute(
            text("ALTER TABLE pg_temp.replies RENAME COLUMN model_parse TO saved_parse")
        )
    assert await kpi_export._write_export(*args) == 1
    failed = capsys.readouterr()
    assert failed.out == ""
    assert failed.err == "Отсутствуют объекты схемы: столбец replies.model_parse\n"
    assert all(marker not in failed.out + failed.err + caplog.text for marker in markers)
    assert not index_reader.in_transaction()

    async with index_reader.begin():
        await index_reader.execute(
            text("ALTER TABLE pg_temp.replies RENAME COLUMN saved_parse TO model_parse")
        )
        await index_reader.execute(
            text("ALTER TABLE pg_temp.messages DROP COLUMN subject, DROP COLUMN body")
        )
        await index_reader.execute(text("ALTER TABLE pg_temp.replies DROP COLUMN raw_body"))
        await index_reader.execute(
            text("ALTER TABLE pg_temp.agent_drafts DROP COLUMN body, DROP COLUMN final_body")
        )
        await index_reader.execute(text("ALTER TABLE pg_temp.domains DROP COLUMN host"))
    assert await kpi_export._write_export(*args) == 0
    reduced = capsys.readouterr()
    assert reduced.out == captured.out
    assert reduced.err == ""
    assert all(marker not in reduced.out + reduced.err + caplog.text for marker in markers)
    assert await _compare_samples(index_reader, [20] * 5) == index_rows
    assert not index_reader.in_transaction()


async def test_index_returns_only_integer_columns(index_reader: AsyncSession) -> None:
    await _seed(index_reader)
    async with kpi_export.snapshot(index_reader) as active:
        result = await active.execute(text(Q))
        assert list(result.keys()) == [
            "code",
            "place",
            "result_id",
            "date_utc",
            "run_or_thread",
            "page",
            "site_row",
            "step",
            "kind",
        ]
        rows = result.all()
    assert len(rows) == 100
    for row in rows:
        assert len(row) == 9
        for value in row:
            assert isinstance(value, int)
            assert not isinstance(value, bool)
