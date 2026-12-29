"""Строка 56. Команда разбора очереди на синтетических данных PostgreSQL."""

from __future__ import annotations

import csv
import re
import runpy
import socket
import sys
from collections.abc import AsyncIterator
from datetime import time, timedelta
from pathlib import Path
from time import perf_counter

import pytest
from backend.config import outreach as cfg
from backend.config import sales as sales_cfg
from backend.features.core.domain import MessageStatus, Stage
from backend.features.core.models.domain import DomainModel
from backend.features.core.models.outreach import (
    CampaignModel,
    MessageModel,
    SenderModel,
    ThreadModel,
)
from backend.features.sales import hypotheses, resume_queue, resume_reasons
from backend.features.sales.models import (
    LeadStatus,
    SalesChainTemplateModel,
    SalesHypothesisModel,
    SalesLeadModel,
    SalesSettingsModel,
    SalesThreadModel,
)
from backend.features.sales.resume_reasons import Decision, Reason
from backend.features.sales.resume_rows import ResumeRow
from backend.shared.spreadsheet import FORMULA_START
from coverage import Coverage
from sqlalchemy import event, select, text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession, async_sessionmaker
from tests import test_sales_resume_reasons as queue
from tests import test_sales_resume_rows as sample
from tests import test_sales_send_world as w

NOW = sample.NOW
HEADER = ["Письмо", "Лид", "Гипотеза", "Шаг", "Причина", "Дней ждёт", "Что делать"]
MODELS = (
    DomainModel,
    SalesHypothesisModel,
    SalesSettingsModel,
    SalesChainTemplateModel,
    SenderModel,
    CampaignModel,
    ThreadModel,
    SalesLeadModel,
    SalesThreadModel,
    MessageModel,
)


@pytest.fixture
async def world(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> w.World:
    result = await w.world(session, monkeypatch)
    monkeypatch.setattr(sales_cfg, "AUTOSEND", True)
    monkeypatch.setattr(sales_cfg, "SEND_DAYS", frozenset(range(5)))
    monkeypatch.setattr(sales_cfg, "SEND_OPENS", time(9))
    monkeypatch.setattr(sales_cfg, "SEND_CLOSES", time(17))
    monkeypatch.setattr(cfg, "direction_limit", lambda stage: 1)
    monkeypatch.setattr(cfg, "direction_unread", lambda stage: None)
    monkeypatch.setattr(cfg, "FOLLOWUP_PER_SENDER_PER_DAY", 2)
    monkeypatch.setattr(cfg, "FOLLOWUP_PER_SENDER_PER_HOUR", 2)
    monkeypatch.setattr(cfg, "FOLLOWUP_GAP_MIN", 15)
    return result


@pytest.fixture
async def connection(
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[AsyncConnection]:
    """Отдельное соединение позволяет начать настоящий снимок после подготовки."""
    bind = session.bind
    assert bind is not None
    engine = bind.engine if isinstance(bind, AsyncConnection) else bind
    async with engine.connect() as conn:
        try:
            async with conn.begin():
                for model in MODELS:
                    name = model.__tablename__
                    await conn.execute(
                        text(f"CREATE TEMP TABLE {name} AS TABLE public.{name} WITH NO DATA")
                    )
                # health.cuts группирует все поля ящика по его первичному ключу.
                await conn.execute(
                    text(
                        "ALTER TABLE pg_temp.senders ADD CONSTRAINT resume_box_pk PRIMARY KEY (id)"
                    )
                )
                await conn.execute(text("SET search_path TO pg_temp, pg_catalog, public"))
            monkeypatch.setattr(resume_queue, "SessionFactory", async_sessionmaker(conn))
            yield conn
        finally:
            await conn.invalidate()


async def _copy(session: AsyncSession, connection: AsyncConnection) -> None:
    """Копируем синтетические строки без фиксации основной тестовой транзакции."""
    await session.flush()
    async with connection.begin():
        for model in MODELS:
            table = model.__table__
            rows = (await session.execute(select(table))).mappings().all()
            if rows:
                await connection.execute(table.insert(), [dict(row) for row in rows])


def _args(path: Path, *extra: str) -> list[str]:
    return ["--date", NOW.isoformat(), "--output", str(path), *extra]


def _rows(path: Path) -> list[list[str]]:
    with path.open(encoding="utf-8", newline="") as stream:
        header, *rows = csv.reader(stream, strict=True)
    assert header == HEADER
    assert all(len(row) == 7 for row in rows)
    assert not any(cell.startswith(FORMULA_START) for row in rows for cell in row)
    return rows


def _read_only(sql: str) -> bool:
    control = r"(?:SAVEPOINT|RELEASE SAVEPOINT|ROLLBACK TO SAVEPOINT) SA_SAVEPOINT_[0-9]+"
    if re.fullmatch(control, sql):
        return True
    writes = r"\b(?:INSERT|UPDATE|DELETE|MERGE|CREATE|DROP|ALTER|TRUNCATE|COPY|INTO)\b"
    return sql.startswith(("SELECT ", "WITH ")) and ";" not in sql and not re.search(writes, sql)


def test_read_only_statements() -> None:
    assert _read_only("SAVEPOINT SA_SAVEPOINT_1")
    assert _read_only("RELEASE SAVEPOINT SA_SAVEPOINT_1")
    assert _read_only("ROLLBACK TO SAVEPOINT SA_SAVEPOINT_2")
    assert _read_only("WITH ITEMS AS (SELECT 1) SELECT * FROM ITEMS")
    assert not _read_only("WITH ITEMS AS (DELETE FROM MESSAGES RETURNING ID) SELECT * FROM ITEMS")
    assert not _read_only("UPDATE MESSAGES SET STEP = 1")
    assert not _read_only("SELECT 1; DELETE FROM MESSAGES")
    assert not _read_only("SAVEPOINT SA_SAVEPOINT_1; DROP TABLE MESSAGES")
    assert not _read_only("COMMIT")


async def _run(connection: AsyncConnection, args: list[str]) -> tuple[float, int]:
    statements: list[str] = []

    def record(*values: object) -> None:
        statements.append(str(values[2]).strip().upper())

    def forbidden(*args: object, **kwargs: object) -> None:
        pytest.fail("Команда попыталась обратиться к сети")

    event.listen(connection.sync_connection, "before_cursor_execute", record)
    try:
        with pytest.MonkeyPatch.context() as guard:
            guard.setattr(socket, "getaddrinfo", forbidden)
            guard.setattr(socket.socket, "connect", forbidden)
            guard.setattr(socket.socket, "connect_ex", forbidden)
            started = perf_counter()
            code = await resume_queue.main(args)
            elapsed = perf_counter() - started
    finally:
        event.remove(connection.sync_connection, "before_cursor_execute", record)
    assert code == 0
    assert statements[:3] == [
        "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY",
        "SHOW TRANSACTION_READ_ONLY",
        "SHOW TRANSACTION_ISOLATION",
    ]
    assert any(sql.startswith(("SELECT ", "WITH ")) for sql in statements[3:])
    rejected = [sql.split()[0] for sql in statements[3:] if not _read_only(sql)]
    assert rejected == []
    assert not connection.in_transaction()
    return elapsed, len(statements)


async def test_read_requires_sender_primary_key(
    session: AsyncSession, world: w.World, connection: AsyncConnection
) -> None:
    message, _ = await queue._make(session, world, 21)
    await _copy(session, connection)
    decisions, day = await resume_queue._read(NOW, None)
    report_decisions, report_day, stuck = await resume_queue._read_report(NOW, None)
    assert report_decisions == decisions
    assert report_day == day
    assert stuck == []
    assert [(item.row.message_id, item.reason) for item in decisions] == [
        (message.id, Reason.READY),
    ]
    assert (day.first, day.followups) == (1, 0)
    assert not connection.in_transaction()
    async with connection.begin():
        await connection.execute(text("ALTER TABLE pg_temp.senders DROP CONSTRAINT resume_box_pk"))
    with pytest.raises(ProgrammingError) as failure:
        await resume_queue._read(NOW, None)
    assert failure.value.orig.sqlstate == "42803"
    statement = " ".join((failure.value.statement or "").upper().split())
    assert statement.startswith("SELECT ")
    assert "GROUP BY SENDERS.ID" in statement
    assert not connection.in_transaction()


async def test_report_and_shared_limit(
    session: AsyncSession,
    world: w.World,
    connection: AsyncConnection,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    first, first_lead = await queue._make(session, world, 1)
    later, later_lead = await queue._make(session, world, 2, followup=True)
    closed, rejected = await queue._make(session, world, 3)
    rejected.status = LeadStatus.REJECTED
    rejected.name = "Hidden Sample Name"
    closed.body = "Hidden Sample Body"
    second = await hypotheses.add(session, "=HiddenHypothesis", None)
    other, other_lead = await queue._make(session, world, 4)
    other_lead.hypothesis_id = second.id
    other_lead.updated_at = sample.BEFORE
    other.updated_at = sample.OVERDUE
    await _copy(session, connection)
    before = await sample._snapshot(session)
    path = tmp_path / "all.csv"
    await _run(connection, _args(path))
    captured = capsys.readouterr()
    assert captured.err == ""
    own = str(world.hypothesis_id)
    action = "Учитывать в плане на ближайшее допустимое окно отправки."
    stop = "Не писать. Проверить статус лида и стоп-лист."
    rows = _rows(path)
    assert rows == [
        [str(first.id), str(first_lead.id), own, "0", "готово", "27", action],
        [str(closed.id), str(rejected.id), own, "0", Reason.CLOSED.value, "27", stop],
        [str(other.id), str(other_lead.id), str(second.id), "0", "готово", "27", action],
        [str(later.id), str(later_lead.id), own, "1", "готово", "3", action],
    ]
    assert captured.out.splitlines() == [
        f"Включение — {NOW.isoformat()}",
        f"Гипотеза №{own}",
        "Ожидают первых — 2, добивок — 1",
        "Готово — 2",
        f"{Reason.CLOSED.value} — 1, шаг 0. {stop}",
        "Первый день — первых 1, добивок 1",
        f"Гипотеза №{second.id}",
        "Ожидают первых — 1, добивок — 0",
        "Готово — 1",
        "Первый день — первых 0, добивок 0",
    ]
    output = captured.out + path.read_text(encoding="utf-8")
    for marker in ("Hidden", "@", "Example offer", "Test offer", world.sales_box.email):
        assert marker not in output
    filtered = tmp_path / "filtered.csv"
    await _run(connection, _args(filtered, "--hypothesis", str(second.id)))
    assert _rows(filtered) == [rows[2]]
    view = capsys.readouterr().out
    assert view.splitlines() == captured.out.splitlines()[:1] + captured.out.splitlines()[-4:]
    assert await sample._snapshot(session) == before


async def test_unlinked_and_blocked(
    session: AsyncSession,
    world: w.World,
    connection: AsyncConnection,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    message, _ = await queue._make(session, world, 5)
    message.thread_id = None
    await _copy(session, connection)
    monkeypatch.setattr(sales_cfg, "ENABLED", False)
    path = tmp_path / "unlinked.csv"
    await _run(connection, _args(path))
    [row] = _rows(path)
    assert row[:6] == [str(message.id), "", "", "0", "неизвестно", "27"]
    assert row[6] == "Вручную сверить недостающие данные перед возобновлением."
    output = capsys.readouterr().out
    assert "Без гипотезы" in output
    assert "Прогноз ограничен" in output
    assert "Готово — 0" in output
    assert "Первый день — первых 0, добивок 0" in output


async def test_stuck_sending_with_empty_queue(
    session: AsyncSession,
    world: w.World,
    connection: AsyncConnection,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    old, _ = await queue._make(session, world, 31)
    old.status = MessageStatus.SENDING
    old.updated_at = sample.BEFORE
    old.body = "Hidden sending body"
    fresh, _ = await queue._make(session, world, 32)
    fresh.status = MessageStatus.SENDING
    fresh.updated_at = NOW - timedelta(minutes=14, seconds=59)
    foreign = CampaignModel(stage=Stage.DONORS, name="Other stage")
    session.add(foreign)
    await session.flush()
    other = MessageModel(
        campaign_id=foreign.id,
        domain_id=old.domain_id,
        status=MessageStatus.SENDING,
        updated_at=sample.BEFORE,
        idempotency_key="resume-foreign-sending",
    )
    session.add(other)
    await _copy(session, connection)
    before = await sample._snapshot(session)
    path = tmp_path / "stuck.csv"
    await _run(connection, _args(path))
    captured = capsys.readouterr()
    assert captured.err == ""
    assert "Нет ожидающих писем" in captured.out
    assert "Внимание! Писем с неизвестным исходом отправки — 1" in captured.out.splitlines()
    assert f"Письмо №{old.id} в статусе «отправляется» с 2026-12-16 UTC." in captured.out
    assert captured.out.count("в статусе «отправляется»") == 1
    assert f"Письмо №{fresh.id} " not in captured.out
    assert f"Письмо №{other.id} " not in captured.out
    assert "Сверьте журнал почтовой платформы" in captured.out
    assert "решите исход вручную" in captured.out
    assert "«Ушло»" in captured.out
    assert "«Вернуть в очередь»" in captured.out
    assert "повторная отправка" in captured.out
    assert "Hidden sending body" not in captured.out
    assert "@" not in captured.out
    assert _rows(path) == []
    assert await sample._snapshot(session) == before
    async with connection.begin():
        result = await connection.execute(
            select(MessageModel.status, MessageModel.updated_at).where(MessageModel.id == old.id)
        )
        assert result.one() == (MessageStatus.SENDING, sample.BEFORE)


async def test_two_stuck_letters_and_hypothesis_filter(
    session: AsyncSession,
    world: w.World,
    connection: AsyncConnection,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    waiting, _ = await queue._make(session, world, 33)
    boundary, lead = await queue._make(session, world, 34)
    second = await hypotheses.add(session, "Sending boundary", None)
    lead.hypothesis_id = second.id
    boundary.status = MessageStatus.SENDING
    boundary.updated_at = NOW - timedelta(minutes=15)
    old, _ = await queue._make(session, world, 35)
    old.status = MessageStatus.SENDING
    old.updated_at = sample.BEFORE
    await _copy(session, connection)
    path = tmp_path / "two.csv"
    await _run(connection, _args(path))
    output = capsys.readouterr().out
    assert "Внимание! Писем с неизвестным исходом отправки — 2" in output.splitlines()
    warnings = [line for line in output.splitlines() if line.startswith("Письмо №")]
    assert warnings == [
        f"Письмо №{old.id} в статусе «отправляется» с 2026-12-16 UTC.",
        f"Письмо №{boundary.id} в статусе «отправляется» с 2027-01-12 UTC.",
    ]
    assert "Готово — 1" in output
    assert "Первый день — первых 1, добивок 0" in output
    assert [row[0] for row in _rows(path)] == [str(waiting.id)]
    filtered = tmp_path / "one.csv"
    await _run(connection, _args(filtered, "--hypothesis", str(second.id)))
    view = capsys.readouterr().out
    assert "Внимание! Писем с неизвестным исходом отправки — 1" in view.splitlines()
    assert warnings[1] in view
    assert warnings[0] not in view
    assert "Нет ожидающих писем" in view
    assert _rows(filtered) == []


async def test_empty_and_existing_file(
    connection: AsyncConnection,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = tmp_path / "empty.csv"
    args = ["--date", "2027-01-12", "--output", str(path)]
    await _run(connection, args)
    assert _rows(path) == []
    output = capsys.readouterr().out
    assert "2027-01-12T00:00:00+00:00" in output
    assert "Нет ожидающих писем" in output
    assert "Внимание!" not in output
    assert "отправляется" not in output
    path.write_bytes(b"previous result")
    assert await resume_queue.main(args) == 1
    captured = capsys.readouterr()
    assert "Файл уже существует" in captured.err
    assert captured.out == ""
    assert path.read_bytes() == b"previous result"
    _only_file(path)


def _only_file(path: Path) -> None:
    assert list(path.parent.iterdir()) == [path]


@pytest.mark.parametrize("prefix", FORMULA_START)
def test_formula_protection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, prefix: str) -> None:
    row = ResumeRow(1, 2, 3, 0, NOW, 0)
    action = prefix + "SUM(1,2)"
    monkeypatch.setitem(resume_reasons._ACTIONS, Reason.READY, action)
    path = tmp_path / "safe.csv"
    resume_queue._write_csv(path, [Decision(row, Reason.READY)])
    [record] = _rows(path)
    assert record[-1] == "'" + action


@pytest.mark.parametrize(
    ("date", "hypothesis"),
    [
        ("2027-02-29", "1"),
        ("2027-01-12T10:00", "1"),
        ("2027-W02-2", "1"),
        ("2027-01-12", "0"),
        ("2027-01-12", "abc"),
    ],
)
async def test_invalid_args(tmp_path: Path, date: str, hypothesis: str) -> None:
    path = tmp_path / "unchanged.csv"
    path.write_bytes(b"original")
    args = ["--date", date, "--hypothesis", hypothesis, "--output", str(path)]
    with pytest.raises(SystemExit) as failure:
        await resume_queue.main(args)
    assert failure.value.code == 2
    assert path.read_bytes() == b"original"


async def test_read_and_write_errors(
    connection: AsyncConnection,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    missing = tmp_path / "missing" / "queue.csv"
    assert await resume_queue.main(_args(missing)) == 1
    captured = capsys.readouterr()
    assert "Не удалось записать CSV" in captured.err
    assert captured.out == ""
    assert not missing.exists()
    async with connection.begin():
        await connection.execute(text("ALTER TABLE pg_temp.messages DROP COLUMN step"))
    path = tmp_path / "failed.csv"
    assert await resume_queue.main(_args(path)) == 1
    captured = capsys.readouterr()
    assert "Не удалось прочитать очередь" in captured.err
    assert captured.out == ""
    assert not path.exists()
    assert not connection.in_transaction()


async def _populate(connection: AsyncConnection) -> None:
    """Размножаем одну полноценную синтетическую цепочку до 5000 лидов."""
    sources = (
        (SalesLeadModel, lambda i: {"id": i, "email": f"lead{i}@resume.example.test"}),
        (ThreadModel, lambda i: {"id": i}),
        (SalesThreadModel, lambda i: {"thread_id": i, "lead_id": i}),
        (MessageModel, lambda i: {"id": i, "thread_id": i, "idempotency_key": f"load:{i}"}),
    )
    async with connection.begin():
        for model, changes in sources:
            table = model.__table__
            original = (await connection.execute(select(table))).mappings().one()
            copies = [{**original, **changes(i)} for i in range(1000001, 1005000)]
            await connection.execute(table.insert(), copies)


def _check_elapsed(elapsed: float, *, measuring_coverage: bool) -> None:
    # Сбор покрытия замедляет выполнение и искажает замер скорости.
    if not measuring_coverage:
        assert elapsed < 10


def test_five_thousand_leads_time_limit() -> None:
    _check_elapsed(9.999, measuring_coverage=False)
    with pytest.raises(AssertionError):
        _check_elapsed(10.0, measuring_coverage=False)
    _check_elapsed(10.0, measuring_coverage=True)
    _check_elapsed(30.0, measuring_coverage=True)


async def test_five_thousand_leads(
    session: AsyncSession,
    world: w.World,
    connection: AsyncConnection,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    await queue._make(session, world, 1)
    await _copy(session, connection)
    await _populate(connection)
    path = tmp_path / "large.csv"
    elapsed, queries = await _run(connection, _args(path))
    output = capsys.readouterr().out
    with capsys.disabled():
        print(f"5000 лидов — {elapsed:.3f} с, SQL — {queries}")
    assert queries < 200
    rows = _rows(path)
    assert len(rows) == 5000
    assert len({row[0] for row in rows}) == 5000
    assert len({row[1] for row in rows}) == 5000
    assert all(row[4] == "готово" for row in rows)
    assert "Готово — 5000" in output
    assert "Первый день — первых 1, добивок 0" in output
    _check_elapsed(elapsed, measuring_coverage=Coverage.current() is not None)


def test_entrypoint_help(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(sys, "argv", ["resume_queue", "--help"])
    monkeypatch.setattr(resume_queue.engine, "echo", False)
    with pytest.raises(SystemExit) as result:
        runpy.run_path(str(resume_queue.__file__), run_name="__main__")
    assert result.value.code == 0
    output = capsys.readouterr().out
    for option in ("--date", "--hypothesis", "--output"):
        assert option in output
