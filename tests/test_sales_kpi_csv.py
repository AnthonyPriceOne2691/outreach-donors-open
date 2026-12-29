"""Строка 56. Проверка команды и формата Статистики на тестовом PostgreSQL."""

from __future__ import annotations

import csv
import re
import runpy
import sys
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from backend.features.sales import kpi_csv
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession, async_sessionmaker

NOW = datetime(2027, 2, 15, tzinfo=UTC)
MONTH = "2027-01"


@pytest.fixture
async def connection(
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[AsyncConnection]:
    """Команда получает настоящую сессию на соединении с временными таблицами."""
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
    async with engine.connect() as conn:
        try:
            async with conn.begin():
                for name in tables:
                    await conn.execute(
                        text(f"CREATE TEMP TABLE {name} AS TABLE public.{name} WITH NO DATA")
                    )
                await conn.execute(text("SET search_path TO pg_temp, pg_catalog"))
                await _seed(conn)
            monkeypatch.setattr(kpi_csv, "SessionFactory", async_sessionmaker(conn))
            yield conn
        finally:
            await conn.invalidate()


async def _seed(conn: AsyncConnection) -> None:
    statements = (
        "INSERT INTO pg_temp.campaigns (id, stage) VALUES (1, 'sales')",
        """INSERT INTO pg_temp.sales_segment_verdicts (id, verdict, created_at)
           SELECT i, 'accept', :at FROM generate_series(1, 12) AS g(i)""",
        """INSERT INTO pg_temp.messages (id, campaign_id, step, sent_at)
           VALUES (1, 1, 0, :at), (2, 1, 1, :at), (3, 1, 2, :at)""",
        """INSERT INTO pg_temp.replies (id, model_parse, created_at)
           VALUES (1, jsonb_build_object('stage', 'sales', 'kind', 'question'), :at)""",
    )
    for statement in statements:
        await conn.execute(text(statement), {"at": datetime(2027, 1, 15, tzinfo=UTC)})


def _args(
    path: Path,
    unit: str = "сайт",
    project: str = "Продажи",
    month: str = MONTH,
) -> list[str]:
    return ["--month", month, "--unit", unit, "--project", project, "--output", str(path)]


def _statistics_row(path: Path) -> tuple[str, str, int]:
    with path.open(encoding="utf-8", newline="") as stream:
        rows = list(csv.reader(stream, strict=True))
    assert len(rows) == 1
    assert len(rows[0]) == 3
    project, month, value = rows[0]
    assert re.fullmatch(r"[0-9]{4}-(0[1-9]|1[0-2])", month)
    assert re.fullmatch(r"[0-9]+", value)
    assert int(value) >= 0
    return project, month, int(value)


@pytest.mark.parametrize(("unit", "count"), [("сайт", 12), ("письмо", 3), ("ответ", 1)])
async def test_command_and_repeat(
    connection: AsyncConnection,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    unit: str,
    count: int,
) -> None:
    path = tmp_path / "sales.csv"
    args = _args(path, unit)
    assert await kpi_csv.main(args, now=NOW) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    assert captured.out.splitlines() == [
        "Проверено сайтов — 12",
        "Отправлено писем — 3",
        "Разобрано ответов — 1",
        f"Единица в CSV — {unit}",
    ]
    assert _statistics_row(path) == ("Продажи", MONTH, count)
    first = path.read_bytes()
    assert first == f"Продажи,2027-01,{count}\n".encode()
    assert await kpi_csv.main(args, now=NOW) == 0
    assert path.read_bytes() == first
    assert not connection.in_transaction()


async def test_quoted_project_and_empty_current_month(
    connection: AsyncConnection,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    project = 'Продажи, "Восток"'
    path = tmp_path / "quoted.csv"
    args = _args(path, "письмо", project, "2027-02")
    assert await kpi_csv.main(args, now=NOW) == 0
    assert _statistics_row(path) == (project, "2027-02", 0)
    assert path.read_bytes() == '"Продажи, ""Восток""",2027-02,0\n'.encode()
    output = capsys.readouterr().out
    assert "Текущий месяц неполный" in output
    assert output.count("— 0") == 3
    assert not connection.in_transaction()


async def test_one_read_only_snapshot(connection: AsyncConnection, tmp_path: Path) -> None:
    statements: list[str] = []

    def record(*args: object) -> None:
        statements.append(str(args[2]).strip().upper())

    event.listen(connection.sync_connection, "before_cursor_execute", record)
    try:
        assert await kpi_csv.main(_args(tmp_path / "one.csv"), now=NOW) == 0
    finally:
        event.remove(connection.sync_connection, "before_cursor_execute", record)
    assert statements[:3] == [
        "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY",
        "SHOW TRANSACTION_READ_ONLY",
        "SHOW TRANSACTION_ISOLATION",
    ]
    assert len(statements) == 4
    assert statements[3].startswith("WITH ")
    assert not connection.in_transaction()


@pytest.mark.parametrize(
    ("index", "value", "message"),
    [
        (1, "2027-13", "ГГГГ-ММ"),
        (1, "2027-03", "Будущий месяц"),
        (3, "черновик", "--unit"),
        (5, "  ", "имя проекта"),
        (5, "Продажи\nВосток", "имя проекта"),
        (5, "Продажи\rВосток", "имя проекта"),
    ],
)
async def test_invalid_arguments_preserve_file(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    index: int,
    value: str,
    message: str,
) -> None:
    path = tmp_path / "existing.csv"
    path.write_bytes(b"original")
    args = _args(path)
    args[index] = value
    with pytest.raises(SystemExit) as failure:
        await kpi_csv.main(args, now=NOW)
    assert failure.value.code == 2
    assert message in capsys.readouterr().err
    assert path.read_bytes() == b"original"


@pytest.mark.parametrize("prefix", ["=", "+", "-", "@", "\t", "\r", "\n"])
async def test_formula_project_rejected_before_export(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    prefix: str,
) -> None:
    def unexpected_session() -> None:
        pytest.fail("При отказе имени проекта нельзя открывать сессию базы")

    monkeypatch.setattr(kpi_csv, "SessionFactory", unexpected_session)
    path = tmp_path / "existing.csv"
    path.write_bytes(b"original")
    args = _args(path)
    args[4:6] = [f"--project={prefix}1+2"]
    with pytest.raises(SystemExit) as failure:
        await kpi_csv.main(args, now=NOW)
    assert failure.value.code == 2
    captured = capsys.readouterr()
    assert "имя проекта" in captured.err
    assert "формулы" in captured.err
    assert captured.out == ""
    assert path.read_bytes() == b"original"


async def test_safe_project_keeps_three_columns(
    connection: AsyncConnection,
    tmp_path: Path,
) -> None:
    project = 'Продажи + Восток, "А-1"'
    path = tmp_path / "safe.csv"
    assert await kpi_csv.main(_args(path, project=project), now=NOW) == 0
    assert _statistics_row(path) == (project, MONTH, 12)
    assert not connection.in_transaction()


async def test_write_failure_is_visible(
    connection: AsyncConnection,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = tmp_path / "missing" / "sales.csv"
    assert await kpi_csv.main(_args(path), now=NOW) == 1
    captured = capsys.readouterr()
    assert "Не удалось записать CSV" in captured.err
    assert captured.out == ""
    assert not path.exists()
    assert not connection.in_transaction()


async def test_read_failure_preserves_file(
    connection: AsyncConnection,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = tmp_path / "previous.csv"
    path.write_bytes(b"original")
    async with connection.begin():
        await connection.execute(text("DROP TABLE pg_temp.messages"))
    assert await kpi_csv.main(_args(path), now=NOW) == 1
    captured = capsys.readouterr()
    assert "Не удалось прочитать показатели" in captured.err
    assert captured.out == ""
    assert path.read_bytes() == b"original"
    assert not connection.in_transaction()


def test_entrypoint_help(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(sys, "argv", ["kpi_csv", "--help"])
    monkeypatch.setattr(kpi_csv.engine, "echo", False)
    with pytest.raises(SystemExit) as exit_code:
        runpy.run_path(str(kpi_csv.__file__), run_name="__main__")
    assert exit_code.value.code == 0
    output = capsys.readouterr().out
    for option in ("--month", "--unit", "--project", "--output"):
        assert option in output
