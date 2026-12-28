"""Разовая нормализация на синтетических строках изолированной базы PostgreSQL."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from typing import Any

import pytest
from backend.cli import judge_normalize
from backend.cli.main import _COMMANDS, build_parser
from backend.features.access.repository import AccessRepository
from backend.features.core.domain import AuditAction, Stage
from backend.features.core.models.access import AuditLogModel
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession
from tests.test_judge_legacy_copy import _examples, _snapshot
from tests.test_send_race import committed_sessions


async def _run(session: AsyncSession, monkeypatch: pytest.MonkeyPatch, *options: str) -> int:
    connection = session.bind
    assert isinstance(connection, AsyncConnection)
    outer = connection.get_transaction()
    assert outer is not None
    assert outer.is_active
    args = build_parser().parse_args(["judge-normalize", *options])
    handler = _COMMANDS[args.command]
    assert handler is judge_normalize.cmd_judge_normalize

    # Исходные строки принадлежат внешней транзакции теста. Команда управляет
    # собственной точкой сохранения на том же соединении PostgreSQL.
    async with AsyncSession(connection, join_transaction_mode="create_savepoint") as command:
        with monkeypatch.context() as patch:
            patch.setattr(judge_normalize, "in_session", lambda work: work(command))
            result = await handler(args)
        assert not command.in_transaction()
    assert outer.is_active
    assert not session.in_transaction()
    return result


async def _seed(session: AsyncSession, *, ambiguous: bool = False) -> list[dict[str, Any]]:
    rows = _examples()
    if ambiguous:
        rows[1].facts["verdict"] = None
        del rows[4].facts["why"]
    session.add_all(rows)
    await session.flush()
    before = await _snapshot(session, original=True)
    assert len(before) == 6
    await session.commit()
    return before


async def _journal(session: AsyncSession) -> list[AuditLogModel]:
    statement = (
        select(AuditLogModel)
        .where(AuditLogModel.target == "advertisers:judge-normalize")
        .order_by(AuditLogModel.id)
    )
    return list(await session.scalars(statement))


async def _locations(session: AsyncSession) -> dict[int, str]:
    rows = await session.execute(
        text("SELECT id, CAST(ctid AS text) FROM advertiser_judgements ORDER BY id")
    )
    return dict(rows.tuples().all())


def test_only_full_apply_is_accepted() -> None:
    parser = build_parser()
    assert parser.parse_args(["judge-normalize"]).apply is False
    assert parser.parse_args(["judge-normalize", "--apply"]).apply is True
    for flag in ("--a", "--ap", "--app", "--appl", "--yes"):
        with pytest.raises(SystemExit) as refused:
            parser.parse_args(["judge-normalize", flag])
        assert refused.value.code == 2


async def test_preview_only_counts(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    before = await _seed(session)
    locations = await _locations(session)
    await session.commit()
    assert await _run(session, monkeypatch) == 0
    printed = capsys.readouterr()
    assert printed.out == "6 2 0\n"
    assert printed.err == ""
    assert await _snapshot(session, original=True) == before
    assert await _locations(session) == locations
    assert await _journal(session) == []


async def test_apply_and_repeat(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    before = await _seed(session)
    locations = await _locations(session)
    await session.commit()
    expected = deepcopy(before)
    for index in (0, 3):
        expected[index]["facts"]["verdict"] = ""

    assert await _run(session, monkeypatch, "--apply") == 0
    printed = capsys.readouterr()
    assert printed.out == "6 2 0\n"
    assert printed.err == ""
    assert await _snapshot(session, original=True) == expected
    written = await _locations(session)
    assert {key for key in locations if locations[key] != written[key]} == {
        before[0]["id"],
        before[3]["id"],
    }
    [entry] = await _journal(session)
    assert entry.action == AuditAction.RUN_STARTED
    assert entry.details == {
        "этап": Stage.ADVERTISERS.value,
        "кто": "консоль",
        "действие": "нормализация записей судьи рекламодателей",
        "всего": 6,
        "исправлено": 2,
        "неоднозначных": 0,
    }
    await session.commit()

    assert await _run(session, monkeypatch, "--apply") == 0
    printed = capsys.readouterr()
    assert printed.out == "6 0 0\n"
    assert printed.err == ""
    assert await _snapshot(session, original=True) == expected
    assert await _locations(session) == written
    first, second = await _journal(session)
    assert first.details is not None
    assert second.details is not None
    assert first.details["исправлено"] == 2
    assert second.details["исправлено"] == 0


async def test_ambiguity_prevents_all_changes(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    before = await _seed(session, ambiguous=True)
    locations = await _locations(session)
    await session.commit()
    assert await _run(session, monkeypatch) == 0
    printed = capsys.readouterr()
    assert printed.out == "6 2 2\n"
    assert printed.err == ""
    assert await _run(session, monkeypatch, "--apply") == 1
    printed = capsys.readouterr()
    assert printed.out == ""
    assert printed.err == "Есть неоднозначные записи. Исправление отменено.\n"
    assert await _snapshot(session, original=True) == before
    assert await _locations(session) == locations
    assert await _journal(session) == []


async def test_journal_failure_rolls_back_update(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    before = await _seed(session)
    locations = await _locations(session)
    await session.commit()
    observed: list[int] = []
    original_record = AccessRepository.record

    async def fail_record(repo: AccessRepository, action: AuditAction, **kwargs: Any) -> None:
        await original_record(repo, action, **kwargs)
        active = repo._session
        assert active is not session
        await active.flush()
        [entry] = await _journal(active)
        assert entry.action == AuditAction.RUN_STARTED
        rows = await _snapshot(active, original=True)
        assert len(rows) == len(before)
        observed.append(sum("verdict" not in row["facts"] for row in rows))
        raise RuntimeError("archive.example — синтетическое содержимое записи")

    monkeypatch.setattr(AccessRepository, "record", fail_record)
    assert await _run(session, monkeypatch, "--apply") == 2
    assert observed == [0]
    printed = capsys.readouterr()
    assert printed.out == ""
    assert printed.err == "Ошибка нормализации. Сверьте доступ к базе и журнал действий.\n"
    assert await _snapshot(session, original=True) == before
    assert await _locations(session) == locations
    assert await _journal(session) == []


async def _run_committed(command: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> int:
    args = build_parser().parse_args(["judge-normalize", "--apply"])
    with monkeypatch.context() as patch:
        patch.setattr(judge_normalize, "in_session", lambda work: work(command))
        return await _COMMANDS[args.command](args)


def _pause_before_commit(monkeypatch: pytest.MonkeyPatch) -> tuple[asyncio.Event, asyncio.Event]:
    """Остановить команду после настоящих UPDATE и записи журнала внутри транзакции."""
    ready = asyncio.Event()
    release = asyncio.Event()
    apply = judge_normalize._apply

    async def paused(session: AsyncSession, plan: judge_normalize._Plan) -> None:
        await apply(session, plan)
        ready.set()
        await release.wait()

    monkeypatch.setattr(judge_normalize, "_apply", paused)
    return ready, release


async def test_concurrent_writer_waits_and_keeps_change(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async with committed_sessions() as factory, factory() as command, factory() as peer:
        before = await _seed(peer)
        peer_pid = await peer.scalar(text("SELECT pg_backend_pid()"))
        assert isinstance(peer_pid, int)
        ready, release = _pause_before_commit(monkeypatch)

        async def write_other_row() -> None:
            # У этой строки verdict уже есть. Построчный замок исправляемых строк её не защитит.
            changed = await peer.scalar(
                text("UPDATE advertiser_judgements SET seen = :value WHERE id = :id RETURNING id"),
                {"value": "Запись соседа", "id": before[1]["id"]},
            )
            assert changed == before[1]["id"]
            await peer.commit()

        async with asyncio.timeout(15), asyncio.TaskGroup() as group:
            applying = group.create_task(_run_committed(command, monkeypatch))
            await ready.wait()
            writer = group.create_task(write_other_row())
            try:
                blocked = text("SELECT pg_backend_pid() = ANY(pg_blocking_pids(:pid))")
                while not await command.scalar(blocked, {"pid": peer_pid}):
                    assert not writer.done(), "сосед записал строку до завершения применения"
                    await asyncio.sleep(0.01)
                assert not writer.done()
            finally:
                release.set()

        assert applying.result() == 0
        assert not command.in_transaction()
        printed = capsys.readouterr()
        assert printed.out == "6 2 0\n"
        assert printed.err == ""
        expected = deepcopy(before)
        for index in (0, 3):
            expected[index]["facts"]["verdict"] = ""
        expected[1]["seen"] = "Запись соседа"
        assert await _snapshot(peer, original=True) == expected
        [entry] = await _journal(peer)
        assert entry.details is not None
        assert entry.details["исправлено"] == 2


async def test_busy_table_refuses_after_lock_timeout(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async with committed_sessions() as factory, factory() as command, factory() as peer:
        before = await _seed(peer)
        locations = await _locations(peer)
        # Разрешает предварительное чтение, но мешает взять SHARE ROW EXCLUSIVE.
        await peer.execute(text("LOCK TABLE advertiser_judgements IN ROW EXCLUSIVE MODE"))
        clock = asyncio.get_running_loop()
        started = clock.time()
        try:
            async with asyncio.timeout(15):
                result = await _run_committed(command, monkeypatch)
            elapsed = clock.time() - started
        finally:
            await peer.rollback()

        assert result == 1
        assert judge_normalize.LOCK_SECONDS == 5
        assert elapsed >= judge_normalize.LOCK_SECONDS - 0.1
        assert not command.in_transaction()
        printed = capsys.readouterr()
        assert printed.out == ""
        assert printed.err == "Истёк срок ожидания блокировки. Повторите проверку позже.\n"
        assert await _snapshot(peer, original=True) == before
        assert await _locations(peer) == locations
        assert await _journal(peer) == []


async def test_cancel_during_apply_rolls_back_rows_and_journal(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async with committed_sessions() as factory, factory() as command, factory() as peer:
        before = await _seed(peer)
        locations = await _locations(peer)
        ready, release = _pause_before_commit(monkeypatch)
        async with asyncio.timeout(15), asyncio.TaskGroup() as group:
            applying = group.create_task(_run_committed(command, monkeypatch))
            await ready.wait()
            try:
                expected = deepcopy(before)
                for index in (0, 3):
                    expected[index]["facts"]["verdict"] = ""
                assert await _snapshot(command, original=True) == expected
                assert len(await _journal(command)) == 1
                assert await _snapshot(peer, original=True) == before
                assert await _journal(peer) == []
                applying.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await applying
            finally:
                release.set()

        assert applying.cancelled()
        assert not command.in_transaction()
        printed = capsys.readouterr()
        assert printed.out == ""
        assert printed.err == ""
        await peer.rollback()
        await peer.execute(text("LOCK TABLE advertiser_judgements IN ROW EXCLUSIVE MODE NOWAIT"))
        assert await _snapshot(peer, original=True) == before
        assert await _locations(peer) == locations
        assert await _journal(peer) == []
