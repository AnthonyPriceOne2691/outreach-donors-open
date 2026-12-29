"""Строка 56. Месяц Москвы и совместимость декабрьской выгрузки KPI."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime

import pytest
from backend.features.sales import kpi_export, kpi_index, kpi_totals
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

NOW = datetime(2027, 3, 10, tzinfo=UTC)


@pytest.mark.parametrize(
    "month",
    ["2027-1", "2027-00", "2027-13", "0000-01", "2027-01-01", ""],
)
def test_invalid_month(month: str) -> None:
    with pytest.raises(ValueError, match="ГГГГ-ММ"):
        kpi_export.month_period(month, now=NOW)


def test_current_month_at_moscow_new_year() -> None:
    now = datetime(2026, 12, 31, 21, tzinfo=UTC)
    period = kpi_export.month_period("2027-01", now=now)
    previous = kpi_export.month_period("2026-12", now=now)
    assert previous.stop == period.start == now
    assert not previous.incomplete
    assert period.incomplete
    completed = kpi_export.select_samples([], period=previous)
    assert "incomplete" not in json.loads(kpi_export.export_json(completed, previous))
    empty = kpi_export.select_samples([], period=period)
    report = json.loads(kpi_export.export_json(empty, period))
    assert report["incomplete"] is True
    assert report["period"] == {"from": "2027-01-01", "to": "2027-01-31"}
    for query in (kpi_export.month_period, kpi_index.for_month, kpi_totals.for_month):
        with pytest.raises(ValueError, match="Будущий месяц"):
            query("2027-02", now=now)


def test_month_arguments(capsys: pytest.CaptureFixture[str]) -> None:
    exclude, period = kpi_export._parse_args(["--month", "2024-02", "--exclude", "12"])
    assert exclude == frozenset({(None, 12)})
    assert period.last_day.isoformat() == "2024-02-29"
    assert period.start == datetime(2024, 1, 31, 21, tzinfo=UTC)
    assert period.stop == datetime(2024, 2, 29, 21, tzinfo=UTC)
    with pytest.raises(SystemExit) as failure:
        kpi_export._parse_args(["--month", "2024-02", "--to", "2026-12-27"])
    assert failure.value.code == 2
    assert "либо --month" in capsys.readouterr().err
    with pytest.raises(SystemExit) as invalid:
        kpi_export._parse_args(["--month", "2024-14"])
    assert invalid.value.code == 2
    assert "ГГГГ-ММ" in capsys.readouterr().err


def test_original_december_bytes() -> None:
    expected = (
        '{"period": {"from": "2026-12-01", "to": "2026-12-27"}, "categories": ['
        '{"code": "segment_judge", "total": 0, "step": 1, "shortage": 10, '
        '"items": [], "reserve": []}, '
        '{"code": "first_letter", "total": 1, "step": 1, "shortage": 9, '
        '"items": [{"result_id": 7, "date": "2026-12-27", "verdict": null, '
        '"kind": null, "issues": []}], "reserve": []}, '
        '{"code": "followup", "total": 0, "step": 1, "shortage": 10, '
        '"items": [], "reserve": []}, '
        '{"code": "classifier", "total": 0, "step": 1, "shortage": 10, '
        '"items": [], "reserve": []}, '
        '{"code": "agent", "total": 0, "step": 1, "shortage": 10, '
        '"items": [], "reserve": []}]}'
    )
    group = kpi_export.Group.FIRST_LETTER
    rows = [
        kpi_export.KpiRow(group, 7, datetime(2026, 12, 27, 23, 30, tzinfo=UTC)),
        kpi_export.KpiRow(group, 8, datetime(2026, 12, 28, tzinfo=UTC)),
    ]
    for args in ([], ["--from", "2026-12-01", "--to", "2026-12-27"]):
        exclude, period = kpi_export._parse_args(args)
        samples = kpi_export.select_samples(rows, exclude, period)
        assert kpi_export.export_json(samples, period).encode() == expected.encode()


@pytest.fixture
async def month_reader(session: AsyncSession) -> AsyncIterator[AsyncSession]:
    bind = session.bind
    assert bind is not None
    engine = bind.engine if isinstance(bind, AsyncConnection) else bind
    tables = (
        "sales_segment_verdicts",
        "sales_segment_candidates",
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
                await connection.execute(text("SET TIME ZONE 'America/Los_Angeles'"))
                await connection.execute(
                    text("INSERT INTO pg_temp.campaigns (id, stage) VALUES (1, 'sales')")
                )
                await connection.execute(
                    text(
                        """INSERT INTO pg_temp.messages (id, campaign_id, step, sent_at) VALUES
                           (1, 1, 0, '2026-12-31 20:59:59+00'),
                           (2, 1, 0, '2026-12-31 21:00:00+00'),
                           (3, 1, 0, '2027-01-31 23:30:00+03'),
                           (4, 1, 0, '2027-02-01 00:30:00+03')"""
                    )
                )
            async with AsyncSession(bind=connection, expire_on_commit=False) as reader:
                yield reader
        finally:
            await connection.invalidate()


@pytest.mark.parametrize(
    ("month", "ids"),
    [("2026-11", []), ("2026-12", [1]), ("2027-01", [2, 3]), ("2027-02", [4])],
)
async def test_month_sources_agree(
    month_reader: AsyncSession,
    month: str,
    ids: list[int],
) -> None:
    period = kpi_export.month_period(month, now=NOW)
    samples = await kpi_export.read_samples(month_reader, period=period)
    letters = samples[kpi_export.Group.FIRST_LETTER]
    assert [row.result_id for row in letters.primary] == ids
    assert letters.missing == 10 - len(ids)
    assert not letters.reserve
    async with kpi_export.snapshot(month_reader) as reader:
        index = await reader.execute(kpi_index.for_month(month, now=NOW))
        totals = await reader.execute(kpi_totals.for_month(month, now=NOW))
        assert [(row.code, row.result_id) for row in index] == [(2, key) for key in ids]
        expected = [(code, 0, 10) for code in range(1, 6)]
        expected[1] = (2, len(ids), 10 - len(ids))
        assert [tuple(row) for row in totals] == expected
    assert not month_reader.in_transaction()


def test_month_query_requires_both_bounds() -> None:
    period = kpi_export.month_period("2027-01", now=NOW)
    with pytest.raises(ValueError, match="границы периода"):
        kpi_export.month_query("SELECT 1", period)
