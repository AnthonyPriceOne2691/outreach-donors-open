"""Разовая нормализация на синтетических строках изолированной базы PostgreSQL."""

from __future__ import annotations

import argparse
import asyncio
import logging
from copy import deepcopy
from types import FunctionType, SimpleNamespace
from typing import Any

import pytest
from backend.cli import judge_normalize
from backend.cli import main as cli
from backend.cli.main import _COMMANDS, build_parser
from backend.features.access.repository import AccessRepository
from backend.features.core.domain import AuditAction, Stage
from backend.features.core.models.access import AuditLogModel
from sqlalchemy import event, select, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession
from sqlalchemy.orm import Session
from sqlalchemy.util.concurrency import await_only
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


def _previous_menu() -> argparse.ArgumentParser:
    """Меню до переноса. Три изменённых регистрации задаём независимо от command_menu."""
    parser = argparse.ArgumentParser(prog="outreach", description=cli.__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("quota", help="остаток юнитов Ahrefs (бесплатно)")
    run = sub.add_parser("run", help="прогон: выдача, отбор доноров, сохранение")
    run.add_argument("--keywords", required=True, help="файл со списком ключей, по одному в строке")
    run.add_argument("--country", required=True, help="код страны ISO-2, например us")
    run.add_argument(
        "--depth", type=int, default=1, help="страниц выдачи по десять (по умолчанию 1)"
    )
    run.add_argument("--cap", type=int, help="потолок расхода на прогон, юнитов")
    run.add_argument("--yes", action="store_true", help="не спрашивать подтверждения")
    cli.add_access_parser(sub)
    cli.add_keywords_parser(sub)
    cli.add_backfill_parser(sub)
    judge_normalize.add_parser(sub)
    cli.add_review_queue_parser(sub)
    cli.add_doors_parser(sub)
    demo = sub.add_parser(
        "demo-seed",
        help="выдуманные домены рассылки и переписка — чтобы посмотреть экраны",
    )
    demo.add_argument(
        "--clear",
        action="store_true",
        help="убрать выдуманные данные (всё на .example.test), не трогая остальные",
    )
    contacts = sub.add_parser("contacts", help="поиск контактов подходящим донорам")
    contacts.add_argument(
        "--limit", type=int, default=100, help="сколько доноров взять за раз (по умолчанию 100)"
    )
    contacts.add_argument(
        "--no-paid",
        action="store_true",
        help="только бесплатные ступени: MX, страницы (и RDAP, если включена)",
    )
    contacts.add_argument(
        "--browser",
        action="store_true",
        help="ступень браузера для сайтов, которые не открылись обычным запросом",
    )
    contacts.add_argument(
        "--paid-first",
        action="store_true",
        help="сначала платный сервис, добор скрейпером: быстрее, но платных запросов больше",
    )
    cli.add_contact_sweep_parser(sub)
    cli.add_contact_refind_parser(sub)
    cli.add_replies_relabel_parser(sub)
    cli.add_crawl_parser(sub)
    cli.add_advertisers_parser(sub)
    cli.add_letters_parser(sub)
    cli.add_lead_redirect_parser(sub)
    cli.add_lead_letters_parser(sub)
    cli.add_senders_parser(sub)
    cli.add_domains_parser(sub)
    cli.add_mail_test_parser(sub)
    cli.add_prune_parser(sub)
    cli.geo_shares.add_parser(sub)
    cli.geo_top5.add_parser(sub)
    cli.topic_backfill.add_parser(sub)
    cli.add_probe_donor_parser(sub)
    cli.add_probe_advertiser_parser(sub)
    cli.donor_add.add_parser(sub)
    cli.add_sales_parsers(sub)
    return parser


def _commands(parser: argparse.ArgumentParser) -> dict[str, argparse.ArgumentParser]:
    [sub] = [item for item in parser._actions if isinstance(item, argparse._SubParsersAction)]
    return dict(sub.choices)


def _converter(value: object) -> object:
    """Повторная регистрация создаёт замыкания с теми же правилами и границами."""
    if not isinstance(value, FunctionType) or not value.__closure__:
        return value
    captured = tuple(cell.cell_contents for cell in value.__closure__)
    return (
        value.__module__,
        value.__qualname__,
        value.__code__,
        value.__defaults__,
        value.__kwdefaults__,
        captured,
    )


def _arguments(parser: argparse.ArgumentParser) -> list[tuple[object, ...]]:
    return [
        (
            tuple(item.option_strings),
            item.dest,
            type(item),
            _converter(item.type),
            item.required,
            item.default,
            item.nargs,
            item.choices,
            item.const,
            item.help,
        )
        for item in parser._actions
    ]


def test_command_menu_preserves_commands_and_options() -> None:
    previous = _previous_menu()
    current = build_parser()
    expected = _commands(previous)
    actual = _commands(current)
    assert list(actual) == list(expected)
    assert set(actual) == {*_COMMANDS, "run"}
    assert "run" not in _COMMANDS
    assert _COMMANDS["contacts"] is cli.cmd_contacts
    assert _COMMANDS["demo-seed"] is cli.cmd_demo_seed
    assert current.format_help() == previous.format_help()
    for name, old in expected.items():
        assert _arguments(actual[name]) == _arguments(old), name
        assert actual[name].allow_abbrev == old.allow_abbrev, name
    for name in ("run", "demo-seed", "contacts"):
        assert actual[name].format_help() == expected[name].format_help()

    run = ["run", "--keywords", "sample.txt", "--country", "us"]
    for argv in (
        run,
        [*run, "--depth", "3", "--cap", "20", "--yes"],
        ["demo-seed"],
        ["demo-seed", "--clear"],
        ["contacts"],
        ["contacts", "--limit", "7", "--no-paid", "--browser", "--paid-first"],
    ):
        assert current.parse_args(argv) == previous.parse_args(argv)


@pytest.mark.parametrize(
    ("flag", "dest", "low"),
    [("--daily-limit", "daily_limit", 1), ("--young-days", "young_days", 0)],
)
def test_sending_domain_limits(flag: str, dest: str, low: int) -> None:
    args = ["sending-domain", "--domain", "mail.example.test", flag]
    for parser in (_previous_menu(), build_parser()):
        for valid in (low, low + 1):
            parsed = parser.parse_args([*args, str(valid)])
            assert getattr(parsed, dest) == valid
        for invalid in (str(low - 1), "abc"):
            with pytest.raises(SystemExit) as refused:
                parser.parse_args([*args, invalid])
            assert refused.value.code == 2


def test_only_full_apply_is_accepted() -> None:
    parser = build_parser()
    assert parser.parse_args(["judge-normalize"]).apply is False
    assert parser.parse_args(["judge-normalize", "--apply"]).apply is True
    for flag in ("--a", "--ap", "--app", "--appl", "--yes"):
        with pytest.raises(SystemExit) as refused:
            parser.parse_args(["judge-normalize", flag])
        assert refused.value.code == 2


async def test_failure_on_row_501_restores_scan_and_transaction(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Поломка — сбой в начале второй пачки оставляет фильтр, курсор, замок или часть правок."""
    async with committed_sessions() as factory, factory() as command, factory() as peer:
        for number in range(501):
            row = _examples()[0]
            row.target_root = f"batch{number:04d}.example"
            row.context_print = f"{number:064x}"
            peer.add(row)
        await peer.flush()
        before = await _snapshot(peer, original=True)
        assert len(before) == 501
        assert all("verdict" not in row["facts"] for row in before)
        locations = await _locations(peer)
        await peer.commit()
        logger = logging.getLogger(judge_normalize.judge_facts.__name__)
        filters = list(logger.filters)
        classify = judge_normalize.classify_facts
        stream = command.stream
        cursors: list[Any] = []
        counts: list[int] = []

        async def track_stream(statement: Any) -> Any:
            cursor = await stream(statement)
            cursors.append(cursor)
            counts.append(0)
            return cursor

        def fail_on_second_batch(body: object) -> Any:
            counts[-1] += 1
            if len(counts) == 2 and counts[-1] == 501:
                raise RuntimeError("batch0500.example")
            return classify(body)

        with monkeypatch.context() as patch:
            patch.setattr(command, "stream", track_stream)
            patch.setattr(judge_normalize, "classify_facts", fail_on_second_batch)
            assert await _run_committed(command, monkeypatch) == 2
        assert counts == [501, 501]
        assert all(cursor.closed for cursor in cursors)
        assert logger.filters == filters
        assert not command.in_transaction()
        printed = capsys.readouterr()
        assert printed.out == ""
        assert printed.err == "Ошибка нормализации. Сверьте доступ к базе и журнал действий.\n"
        await peer.execute(text("LOCK TABLE advertiser_judgements IN ROW EXCLUSIVE MODE NOWAIT"))
        assert await _snapshot(peer, original=True) == before
        assert await _locations(peer) == locations
        assert await _journal(peer) == []
        await peer.rollback()
        assert await _run_committed(command, monkeypatch) == 0
        assert capsys.readouterr().out == "501 501 0\n"
        expected = deepcopy(before)
        for item in expected:
            item["facts"]["verdict"] = ""
        assert await _snapshot(peer, original=True) == expected
        [entry] = await _journal(peer)
        assert entry.details is not None
        assert entry.details["исправлено"] == 501


async def test_repeated_number_is_one_planned_correction(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Поломка — повтор одного номера в потоке увеличивает число исправлений."""
    before = await _seed(session)
    stream = session.stream

    async def repeated(_statement: Any) -> Any:
        return await stream(
            text(
                "SELECT id, facts FROM advertiser_judgements UNION ALL "
                "SELECT id, facts FROM advertiser_judgements WHERE id = :duplicate ORDER BY id"
            ),
            {"duplicate": before[0]["id"]},
        )

    monkeypatch.setattr(session, "stream", repeated)
    plan = await judge_normalize._scan(session)
    assert plan.total == 7
    assert plan.ambiguous == 0
    assert plan.missing == {before[0]["id"], before[3]["id"]}
    assert len(plan.missing) == 2
    assert await _snapshot(session, original=True) == before
    assert await _journal(session) == []


async def test_duplicate_returning_id_rolls_back_real_updates(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Поломка — сравнение одних множеств скрывает повтор номера в результате UPDATE."""
    async with committed_sessions() as factory, factory() as command, factory() as peer:
        before = await _seed(peer)
        locations = await _locations(peer)
        scalars = command.scalars
        observed: list[int] = []

        async def duplicate_result(statement: Any) -> list[int]:
            changed = list(await scalars(statement))
            observed.extend(changed)
            return [*changed, changed[0]]

        with monkeypatch.context() as patch:
            patch.setattr(command, "scalars", duplicate_result)
            assert await _run_committed(command, monkeypatch) == 1
        assert sorted(observed) == sorted([before[0]["id"], before[3]["id"]])
        assert not command.in_transaction()
        printed = capsys.readouterr()
        assert printed.out == ""
        assert printed.err == "Номера исправленных строк не совпали с планом.\n"
        assert await _snapshot(peer, original=True) == before
        assert await _locations(peer) == locations
        assert await _journal(peer) == []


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


async def test_ambiguity_after_lock_wait_refuses_apply(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Сосед фиксирует неоднозначность, пока команда ждёт замок после первой проверки."""
    async with committed_sessions() as factory, factory() as command, factory() as peer:
        before = await _seed(peer)
        await peer.execute(
            text(
                "UPDATE advertiser_judgements SET facts = facts || CAST(:patch AS jsonb) "
                "WHERE id = :id"
            ),
            {"patch": '{"verdict": null}', "id": before[1]["id"]},
        )
        expected = deepcopy(before)
        expected[1]["facts"]["verdict"] = None
        assert await _snapshot(peer, original=True) == expected
        locations = await _locations(peer)
        scanned = asyncio.Event()
        plans: list[int] = []
        scan = judge_normalize._scan
        command_pid: int | None = None

        async def observe_scan(active: AsyncSession) -> judge_normalize._Plan:
            nonlocal command_pid
            plan = await scan(active)
            plans.append(plan.ambiguous)
            if len(plans) == 1:
                command_pid = await active.scalar(text("SELECT pg_backend_pid()"))
                scanned.set()
            return plan

        monkeypatch.setattr(judge_normalize, "_scan", observe_scan)
        async with asyncio.timeout(15), asyncio.TaskGroup() as group:
            applying = group.create_task(_run_committed(command, monkeypatch))
            await scanned.wait()
            assert command_pid is not None
            blocked = text("SELECT pg_backend_pid() = ANY(pg_blocking_pids(:pid))")
            while not await peer.scalar(blocked, {"pid": command_pid}):
                assert not applying.done(), "команда завершилась до получения замка"
                await asyncio.sleep(0.01)
            assert plans == [0]
            await peer.commit()

        assert applying.result() == 1
        assert plans == [0, 1]
        assert not command.in_transaction()
        printed = capsys.readouterr()
        assert printed.out == ""
        assert printed.err == "Есть неоднозначные записи. Исправление отменено.\n"
        assert await _snapshot(peer, original=True) == expected
        assert await _locations(peer) == locations
        assert await _journal(peer) == []


async def test_mismatched_updated_ids_roll_back(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """После сканирования пропуск переходит к другой строке при прежнем числе пропусков."""
    before = await _seed(session)
    locations = await _locations(session)
    await session.commit()
    apply = judge_normalize._apply
    observed: list[set[int]] = []

    async def move_gap(active: AsyncSession, plan: judge_normalize._Plan) -> None:
        assert plan.missing == {before[0]["id"], before[3]["id"]}
        await active.execute(
            text(
                "UPDATE advertiser_judgements SET facts = CASE WHEN id = :first "
                "THEN facts || jsonb_build_object('verdict', '') ELSE facts - 'verdict' END "
                "WHERE id IN (:first, :second)"
            ),
            {"first": before[0]["id"], "second": before[1]["id"]},
        )
        rows = await _snapshot(active, original=True)
        observed.append({row["id"] for row in rows if "verdict" not in row["facts"]})
        await apply(active, plan)

    monkeypatch.setattr(judge_normalize, "_apply", move_gap)
    assert await _run(session, monkeypatch, "--apply") == 1
    assert observed == [{before[1]["id"], before[3]["id"]}]
    printed = capsys.readouterr()
    assert printed.out == ""
    assert printed.err == "Номера исправленных строк не совпали с планом.\n"
    assert await _snapshot(session, original=True) == before
    assert await _locations(session) == locations
    assert await _journal(session) == []


async def test_total_deadline_after_apply_rolls_back_rows_and_journal(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Общий срок истекает после записи журнала, перед завершением транзакции."""
    before = await _seed(session)
    locations = await _locations(session)
    await session.commit()
    loop = asyncio.get_running_loop()
    offset = 0
    clock = SimpleNamespace(time=lambda: loop.time() + offset)
    local_asyncio = SimpleNamespace(
        get_running_loop=lambda: clock,
        timeout_at=asyncio.timeout_at,
        sleep=asyncio.sleep,
    )
    apply = judge_normalize._apply
    observed: list[int] = []

    async def expire_after_write(active: AsyncSession, plan: judge_normalize._Plan) -> None:
        nonlocal offset
        await apply(active, plan)
        expected = deepcopy(before)
        for index in (0, 3):
            expected[index]["facts"]["verdict"] = ""
        assert await _snapshot(active, original=True) == expected
        observed.append(len(await _journal(active)))
        offset = judge_normalize.TOTAL_SECONDS + 1

    monkeypatch.setattr(judge_normalize, "asyncio", local_asyncio)
    monkeypatch.setattr(judge_normalize, "_apply", expire_after_write)
    assert await _run(session, monkeypatch, "--apply") == 2
    assert observed == [1]
    printed = capsys.readouterr()
    assert printed.out == ""
    assert printed.err == "Истёк предел времени нормализации. Сверьте журнал действий.\n"
    assert await _snapshot(session, original=True) == before
    assert await _locations(session) == locations
    assert await _journal(session) == []


@pytest.mark.parametrize("pause_at", ["scan", "audit", "before_commit"])
async def test_hold_timeout_releases_table_and_rolls_back(
    pause_at: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Срок истекает при втором чтении, после аудита или перед фиксацией."""
    assert 0 < judge_normalize.HOLD_SECONDS < judge_normalize.TOTAL_SECONDS
    monkeypatch.setattr(judge_normalize, "HOLD_SECONDS", 1)
    async with committed_sessions() as factory, factory() as command, factory() as peer:
        before = await _seed(peer)
        locations = await _locations(peer)
        peer_pid = await peer.scalar(text("SELECT pg_backend_pid()"))
        scan = judge_normalize._scan
        apply = judge_normalize._apply
        scans = 0
        observed: list[str] = []
        pause = asyncio.Event()

        async def stalled_scan(active: AsyncSession) -> judge_normalize._Plan:
            nonlocal scans
            scans += 1
            if scans == 2 and pause_at == "scan":
                assert await active.scalar(text("SELECT pg_backend_pid()")) != peer_pid
                observed.append("scan")
                await pause.wait()
            return await scan(active)

        def delay_commit(active: Session) -> None:
            assert active.in_transaction()
            observed.append("before_commit")
            # В обработчике SQLAlchemy передаём управление циклу событий.
            await_only(asyncio.sleep(2))
            observed.append("delay_finished")

        async def stalled_apply(active: AsyncSession, plan: judge_normalize._Plan) -> None:
            await apply(active, plan)
            expected = deepcopy(before)
            for index in (0, 3):
                expected[index]["facts"]["verdict"] = ""
            assert await _snapshot(active, original=True) == expected
            assert len(await _journal(active)) == 1
            assert await _snapshot(peer, original=True) == before
            assert await _journal(peer) == []
            if pause_at == "before_commit":
                event.listen(active.sync_session, "before_commit", delay_commit)
                return
            observed.append("audit")
            await pause.wait()

        monkeypatch.setattr(judge_normalize, "_scan", stalled_scan)
        monkeypatch.setattr(judge_normalize, "_apply", stalled_apply)
        async with asyncio.timeout(10):
            result = await _run_committed(command, monkeypatch)

        assert scans == 2
        assert observed == [pause_at]
        assert result == judge_normalize.EXIT_HOLD_TIMEOUT == 7
        assert not command.in_transaction()
        printed = capsys.readouterr()
        assert printed.out == ""
        assert printed.err == "Истёк срок удержания таблицы. Изменения отменены.\n"
        await peer.execute(text("LOCK TABLE advertiser_judgements IN ROW EXCLUSIVE MODE NOWAIT"))
        assert await _snapshot(peer, original=True) == before
        assert await _locations(peer) == locations
        assert await _journal(peer) == []
        async with asyncio.timeout(3):
            changed = await peer.scalar(
                text("UPDATE advertiser_judgements SET seen = :value WHERE id = :id RETURNING id"),
                {"value": "Запись после отката", "id": before[0]["id"]},
            )
            assert changed == before[0]["id"]
            await peer.commit()
        expected = deepcopy(before)
        expected[0]["seen"] = "Запись после отката"
        assert await _snapshot(command, original=True) == expected
        assert await _journal(command) == []


@pytest.mark.parametrize("expire_at", ["after_apply", "before_commit"])
async def test_hold_deadline_checked_before_commit(
    expire_at: str,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """После записи время истекло до следующего переключения задач."""
    before = await _seed(session)
    locations = await _locations(session)
    await session.commit()
    loop = asyncio.get_running_loop()
    offset = 0
    clock = SimpleNamespace(time=lambda: loop.time() + offset)
    local_asyncio = SimpleNamespace(
        get_running_loop=lambda: clock,
        timeout_at=asyncio.timeout_at,
        sleep=asyncio.sleep,
    )
    apply = judge_normalize._apply
    observed: list[int] = []

    def expire_before_commit(active: Session) -> None:
        nonlocal offset
        assert active.in_transaction()
        offset = judge_normalize.HOLD_SECONDS + 1

    async def expire_hold(active: AsyncSession, plan: judge_normalize._Plan) -> None:
        nonlocal offset
        await apply(active, plan)
        observed.append(len(await _journal(active)))
        if expire_at == "before_commit":
            event.listen(active.sync_session, "before_commit", expire_before_commit)
        else:
            offset = judge_normalize.HOLD_SECONDS + 1

    monkeypatch.setattr(judge_normalize, "asyncio", local_asyncio)
    monkeypatch.setattr(judge_normalize, "_apply", expire_hold)
    assert await _run(session, monkeypatch, "--apply") == 7
    assert observed == [1]
    printed = capsys.readouterr()
    assert printed.out == ""
    assert printed.err == "Истёк срок удержания таблицы. Изменения отменены.\n"
    assert await _snapshot(session, original=True) == before
    assert await _locations(session) == locations
    assert await _journal(session) == []


async def test_hold_timeout_after_commit_does_not_claim_rollback(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Фиксация состоялась, но вызывающий не успел получить подтверждение."""
    monkeypatch.setattr(judge_normalize, "HOLD_SECONDS", 1)
    async with committed_sessions() as factory, factory() as command, factory() as peer:
        before = await _seed(peer)
        commit = command.commit
        committed = asyncio.Event()

        async def delayed_confirmation() -> None:
            await commit()
            committed.set()
            await asyncio.sleep(2)

        monkeypatch.setattr(command, "commit", delayed_confirmation)
        async with asyncio.timeout(10):
            result = await _run_committed(command, monkeypatch)

        assert committed.is_set()
        assert result == judge_normalize.EXIT_HOLD_TIMEOUT == 7
        assert not command.in_transaction()
        printed = capsys.readouterr()
        assert printed.out == ""
        assert printed.err == "Истёк срок при фиксации. Сверьте журнал действий.\n"
        await peer.execute(text("LOCK TABLE advertiser_judgements IN ROW EXCLUSIVE MODE NOWAIT"))
        expected = deepcopy(before)
        for index in (0, 3):
            expected[index]["facts"]["verdict"] = ""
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
