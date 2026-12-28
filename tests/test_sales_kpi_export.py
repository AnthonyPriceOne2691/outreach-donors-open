"""Строка 33. Синтетическая проверка отбора и транзакции PostgreSQL."""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from backend.features.core.domain import DraftStatus, Stage
from backend.features.sales import kpi_export as kpi
from backend.features.sales.kpi_export import Group, KpiRow
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession
from tests.conftest import TEST_DSN

AT = datetime(2026, 12, 15, tzinfo=UTC)
TICK = timedelta(microseconds=1)


def _ids(rows: tuple[KpiRow, ...]) -> list[int]:
    return [row.result_id for row in rows]


@pytest.mark.parametrize("group", list(Group))
@pytest.mark.parametrize("size", [0, 4, 9, 10, 11, 19, 20, 23, 40])
def test_counts_and_disjoint_reserve(group: Group, size: int) -> None:
    rows = [KpiRow(group, key, AT) for key in range(1, size + 1)]
    samples = kpi.select_samples(reversed(rows + rows))
    assert set(samples) == set(Group)
    sample = samples[group]
    first = _ids(sample.primary)
    second = _ids(sample.reserve)
    assert sample.available == size
    assert sample.duplicates == size
    assert sample.excluded == 0
    assert len(first) == min(size, 10)
    assert len(second) == min(max(size - 10, 0), 10)
    assert sample.missing == max(10 - size, 0)
    assert sample.reserve_missing == 10 - len(second)
    assert len(set(first + second)) == len(first + second)
    if size <= 10:
        assert first == list(range(1, size + 1))
    assert all(samples[g].missing == 10 for g in Group if g != group)


def test_every_nth_and_reserve_on_remainder() -> None:
    rows = [KpiRow(Group.FIRST_LETTER, key, AT) for key in range(40, 0, -1)]
    sample = kpi.select_samples(rows)[Group.FIRST_LETTER]
    assert _ids(sample.primary) == [4, 8, 12, 16, 20, 24, 28, 32, 36, 40]
    assert _ids(sample.reserve) == [3, 7, 11, 15, 19, 23, 27, 31, 35, 39]
    short = kpi.select_samples(rows[-23:])[Group.FIRST_LETTER]
    assert _ids(short.primary) == [2, 4, 6, 8, 10, 12, 14, 16, 18, 20]
    assert _ids(short.reserve) == [1, 3, 5, 7, 9, 11, 13, 15, 17, 19]


def test_exclude_before_stride_and_category_scope() -> None:
    rows = [KpiRow(Group.AGENT, key, AT) for key in range(1, 22)]
    rows.extend([KpiRow(Group.CLASSIFIER, 1, AT), KpiRow(Group.CLASSIFIER, 2, AT)])
    exclude = kpi.parse_exclusions(["agent:1,agent:3", "2", "agent:1"])
    result = kpi.select_samples(rows, exclude)
    agent = result[Group.AGENT]
    assert (agent.available, agent.excluded) == (18, 3)
    assert _ids(agent.primary) == list(range(4, 14))
    assert _ids(agent.reserve) == list(range(14, 22))
    assert _ids(result[Group.CLASSIFIER].primary) == [1]
    assert result[Group.CLASSIFIER].excluded == 1


@pytest.mark.parametrize("value", ["", "0", "-1", "agent:", "wrong:3", "1,,3"])
def test_bad_exclusion_is_rejected(value: str) -> None:
    with pytest.raises(ValueError):
        kpi.parse_exclusions([value])


def test_period_order_and_agent_start() -> None:
    rows = [
        KpiRow(Group.CLASSIFIER, 1, kpi.STOP),
        KpiRow(Group.CLASSIFIER, 2, kpi.STOP - TICK),
        KpiRow(Group.CLASSIFIER, 3, kpi.START),
        KpiRow(Group.CLASSIFIER, 4, kpi.START - TICK),
        KpiRow(Group.AGENT, 5, kpi.AGENT_START - TICK),
        KpiRow(Group.AGENT, 6, kpi.AGENT_START),
    ]
    result = kpi.select_samples(rows)
    assert _ids(result[Group.CLASSIFIER].primary) == [3, 2]
    assert _ids(result[Group.AGENT].primary) == [6]
    with pytest.raises(ValueError, match="часовой пояс"):
        kpi.select_samples([KpiRow(Group.AGENT, 1, AT.replace(tzinfo=None))])


def test_actual_letter_requires_proven_source() -> None:
    check = partial(kpi._delivery_issues, created_at=AT)
    sent = DraftStatus.SENT
    period = kpi.DEFAULT_PERIOD
    assert check(sent, 2, 3, 2, AT, Stage.SALES, period) == ()
    assert check(sent, 2, 3, 2, kpi.STOP - TICK, Stage.SALES, period) == ()
    for answer in (99, None):
        assert check(sent, 2, 3, answer, AT, Stage.SALES, period) == (kpi.Issue.UNVERIFIED_REPLY,)
    for stage in (Stage.DONORS, None):
        assert check(sent, 2, 3, 2, AT, stage, period) == (kpi.Issue.UNVERIFIED_REPLY,)
    for at in (None, kpi.STOP, kpi.STOP + TICK):
        assert check(sent, 2, 3, 2, at, Stage.SALES, period) == (kpi.Issue.UNVERIFIED_DELIVERY,)
    assert check(sent, 2, None, None, None, None, period) == (kpi.Issue.MISSING_MESSAGE,)
    assert check(DraftStatus.DRAFTED, 2, 3, 2, AT, Stage.SALES, period) == (kpi.Issue.NOT_SENT,)


async def test_delivery_before_draft_is_unverified(reader: AsyncSession) -> None:
    """Даже связанное письмо не подтверждает отправку ещё не созданного черновика."""
    await _seed(reader)
    for sent_at, expected in ((AT - TICK, ["unverified_delivery"]), (AT, []), (AT + TICK, [])):
        async with reader.begin():
            await reader.execute(
                text("UPDATE pg_temp.messages SET sent_at = :sent WHERE id = 17"),
                {"sent": sent_at},
            )
        samples = await kpi.read_samples(reader)
        rows = samples[Group.AGENT].primary
        assert _ids(rows) == [24, 20]
        assert rows[1].at == AT
        assert [issue.value for issue in rows[1].issues] == expected
        payload = json.loads(kpi.export_json(samples))
        agent = next(item for item in payload["categories"] if item["code"] == "agent")
        assert agent["items"][1]["result_id"] == 20
        assert agent["items"][1]["issues"] == expected
        assert not reader.in_transaction()


async def test_delivery_source_and_manual_exclusion(reader: AsyncSession) -> None:
    await _seed(reader)
    async with reader.begin():
        await reader.execute(
            text(
                """INSERT INTO pg_temp.agent_drafts
                   (id, settings_id, reply_id, status, decided_by, sent_message_id, created_at)
                   VALUES (25, 1, 1, 'sent', NULL, 17, :at),
                          (26, 1, 1, 'sent', 'autopilot', 999, :at),
                          (27, 1, 1, 'sent', 'autopilot', 18, :at),
                          (28, 1, 1, 'sent', 'autopilot', 29, :at),
                          (29, 1, 1, 'sent', 'autopilot', 30, :at)"""
            ),
            {"at": AT},
        )
        await reader.execute(
            text(
                """INSERT INTO pg_temp.messages
                   (id, campaign_id, step, sent_at, answers_reply_id)
                   VALUES (29, 2, 100, :at, 1), (30, 1, 100, :stop, 1)"""
            ),
            {"at": AT, "stop": kpi.STOP},
        )
        await reader.execute(
            text("UPDATE pg_temp.agent_drafts SET final_body = 'OTHER_FINAL' WHERE id = 20")
        )
    samples = await kpi.read_samples(reader)
    rows = samples[Group.AGENT].primary
    assert _ids(rows) == [24, 20, 26, 27, 28, 29]
    assert [row.issues for row in rows] == [
        (kpi.Issue.NOT_SENT,),
        (),
        (kpi.Issue.MISSING_MESSAGE,),
        (kpi.Issue.UNVERIFIED_REPLY,),
        (kpi.Issue.UNVERIFIED_REPLY,),
        (kpi.Issue.UNVERIFIED_DELIVERY,),
    ]
    output = kpi.export_json(samples)
    assert "OTHER_FINAL" not in output
    assert "Автоматически" not in output
    assert not reader.in_transaction()


@pytest.fixture
async def reader(session: AsyncSession) -> AsyncIterator[AsyncSession]:
    """Отдельное соединение штатного тестового движка и локальные таблицы.

    Таблицы создаются без данных по схеме стенда. После проверки закрываем
    физическое соединение, чтобы временные таблицы не попали в пул.
    """
    bind = session.bind
    assert bind is not None
    test_engine = bind.engine if isinstance(bind, AsyncConnection) else bind
    async with test_engine.connect() as connection:
        try:
            async with connection.begin():
                for name in (
                    "sales_segment_verdicts",
                    "domains",
                    "campaigns",
                    "messages",
                    "replies",
                    "agent_settings",
                    "agent_drafts",
                ):
                    await connection.execute(
                        text(f"CREATE TEMP TABLE {name} AS TABLE public.{name} WITH NO DATA")
                    )
            async with AsyncSession(bind=connection, expire_on_commit=False) as local:
                yield local
        finally:
            await connection.invalidate()


async def _seed(session: AsyncSession) -> None:
    statements = [
        "INSERT INTO domains (id, host) VALUES (1, 'sample.example')",
        "INSERT INTO campaigns (id, stage) VALUES (1, 'sales'), (2, 'donors')",
        "INSERT INTO agent_settings (id, stage) VALUES (1, 'sales'), (2, 'donors')",
        """INSERT INTO sales_segment_verdicts (id, domain_id, verdict, created_at) VALUES
            (1, 1, 'accept', '2026-12-01 00:00+00'),
            (2, 1, 'review', '2026-12-27 23:59:59+00'),
            (3, 1, 'reject', '2026-12-28 00:00+00'),
            (4, 1, 'pending', '2026-12-15 00:00+00'),
            (5, 1, 'would_reject', '2026-12-15 00:00+00'),
            (6, 1, 'reject', '2026-11-30 23:59:59+00')""",
        """INSERT INTO replies (id, raw_body, model_parse, created_at) VALUES
            (1, 'Вопрос', '{"stage": "sales", "kind": "question"}', :at),
            (2, 'Другой', '{"stage": "donors", "kind": "question"}', :at),
            (3, 'Сбой', '{"stage": "sales", "kind": "parse_failed"}', :at),
            (4, 'Пусто', NULL, :at),
            (5, 'Позже', '{"stage": "sales", "kind": "question"}', :stop)""",
        """INSERT INTO messages
            (id, campaign_id, step, subject, body, sent_at, answers_reply_id) VALUES
            (10, 1, 0, 'Тема', 'Первое', :at, NULL),
            (11, 1, 1, 'Тема', 'Второе', :at, NULL),
            (12, 1, 2, 'Тема', 'Третье', :at, NULL),
            (13, 1, 3, 'Тема', 'Лишнее', :at, NULL),
            (14, 2, 0, 'Тема', 'Другой этап', :at, NULL),
            (15, 1, 0, 'Тема', 'Очередь', NULL, NULL),
            (16, 1, 0, 'Тема', 'Позже', :stop, NULL),
            (17, 1, 100, 'Ответ', 'Автоматически', :at, 1),
            (18, 1, 100, 'Ответ', 'Вручную', :at, 2),
            (19, 1, 1, 'Ответ', 'Вне цепочки', :at, 3)""",
        """INSERT INTO agent_drafts
            (id, settings_id, reply_id, status, body, final_body, decided_by,
             sent_message_id, created_at) VALUES
            (20, 1, 1, 'sent', 'Автоматически', 'Автоматически', 'autopilot', 17, :at),
            (21, 1, 2, 'sent', 'Вручную', 'Вручную', 'operator@example.test', 18, :at),
            (22, 2, 3, 'drafted', 'Другой этап', NULL, NULL, NULL, :at),
            (23, 1, 4, 'drafted', 'Рано', NULL, NULL, NULL, '2026-12-09 23:59:59+00'),
            (24, 1, 5, 'drafted', 'Начало', NULL, NULL, NULL, '2026-12-10 00:00+00')""",
    ]
    async with session.begin():
        for statement in statements:
            await session.execute(text(statement), {"at": AT, "stop": kpi.STOP})


async def test_real_queries_on_synthetic_rows(reader: AsyncSession) -> None:
    await _seed(reader)
    samples = await kpi.read_samples(reader)
    assert not reader.in_transaction()
    assert {group: _ids(sample.primary) for group, sample in samples.items()} == {
        Group.SEGMENT_JUDGE: [1, 2],
        Group.FIRST_LETTER: [10],
        Group.FOLLOWUP: [11, 12],
        Group.CLASSIFIER: [1],
        Group.AGENT: [24, 20],
    }
    assert [row.verdict for row in samples[Group.SEGMENT_JUDGE].primary] == ["accept", "review"]
    assert samples[Group.FIRST_LETTER].primary == (KpiRow(Group.FIRST_LETTER, 10, AT),)
    assert samples[Group.FOLLOWUP].primary[1] == KpiRow(Group.FOLLOWUP, 12, AT)
    assert samples[Group.CLASSIFIER].primary == (KpiRow(Group.CLASSIFIER, 1, AT, kind="question"),)
    assert samples[Group.AGENT].primary[0].issues == (kpi.Issue.NOT_SENT,)
    assert samples[Group.AGENT].primary[1] == KpiRow(Group.AGENT, 20, AT)
    assert set(KpiRow.__dataclass_fields__) == {
        "group",
        "result_id",
        "at",
        "verdict",
        "kind",
        "issues",
    }
    for marker in ("sample.example", "Первое", "Третье", "Вопрос", "Автоматически"):
        assert marker not in repr(samples)
    assert samples[Group.AGENT].missing == 8
    filtered = await kpi.read_samples(reader, kpi.parse_exclusions(["agent:20,11"]))
    assert _ids(filtered[Group.AGENT].primary) == [24]
    assert _ids(filtered[Group.FOLLOWUP].primary) == [12]
    assert filtered[Group.AGENT].missing == 9
    assert filtered[Group.AGENT].excluded == 1
    assert "Автоматически" not in str(kpi.summary(samples))


async def test_snapshot_rejects_write_in_same_session(reader: AsyncSession) -> None:
    await _seed(reader)
    with pytest.raises(DBAPIError) as caught:
        async with kpi.snapshot(reader) as active:
            assert active is reader
            assert await active.scalar(text("SHOW transaction_read_only")) == "on"
            assert await active.scalar(text("SHOW transaction_isolation")) == "repeatable read"
            assert len(await kpi._judges(active)) == 2
            assert len(await kpi._letters(active)) == 3
            assert len(await kpi._replies(active)) == 1
            assert len(await kpi._agents(active)) == 2
            # PostgreSQL разрешает запись во временные таблицы даже в READ ONLY.
            # Проверяем обычную таблицу тестового стенда с заведомо пустым условием.
            await active.execute(text("UPDATE public.domains SET host = host WHERE false"))
    assert getattr(caught.value.orig, "sqlstate", None) == "25006"
    assert not reader.in_transaction()


async def test_wrong_isolation_refuses_snapshot_and_rolls_back(
    reader: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """READ ONLY при READ COMMITTED не обеспечивает единый снимок выгрузки."""
    execute = reader.execute
    rollback = AsyncMock(wraps=reader.rollback)

    async def weaker_isolation(statement: object) -> object:
        assert str(statement) == "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"
        result = await execute(text("SET TRANSACTION ISOLATION LEVEL READ COMMITTED, READ ONLY"))
        assert await reader.scalar(text("SHOW transaction_read_only")) == "on"
        assert await reader.scalar(text("SHOW transaction_isolation")) == "read committed"
        return result

    with monkeypatch.context() as patch:
        patch.setattr(reader, "execute", weaker_isolation)
        patch.setattr(reader, "rollback", rollback)
        with pytest.raises(RuntimeError, match="Не подтверждён единый снимок"):
            async with kpi.snapshot(reader):
                pytest.fail("Выгрузка получила снимок с неверной изоляцией")
        rollback.assert_awaited_once_with()
        assert not reader.in_transaction()
    async with kpi.snapshot(reader) as active:
        assert await active.scalar(text("SHOW transaction_isolation")) == "repeatable read"
    assert not reader.in_transaction()


async def test_existing_transaction_is_refused(reader: AsyncSession) -> None:
    async with reader.begin():
        with pytest.raises(RuntimeError, match="без открытой транзакции"):
            await kpi.read_samples(reader)


async def test_empty_snapshot_reports_all_shortfalls(reader: AsyncSession) -> None:
    samples = await kpi.read_samples(reader)
    assert set(samples) == set(Group)
    for sample in samples.values():
        assert sample.available == 0
        assert sample.primary == sample.reserve == ()
        assert sample.missing == sample.reserve_missing == 10


def _child_env(dsn: str) -> dict[str, str]:
    """Движок читает адрес при импорте, поэтому задаём его до запуска Python."""
    keys = {"STORAGE_DSN", "DSN", "TEST_DSN"}
    env = {k: v for k, v in os.environ.items() if k.upper() not in keys}
    env["STORAGE_DSN"] = dsn
    return env


async def _python(args: list[str], source: bytes, *, dsn: str) -> tuple[int, bytes, bytes]:
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        *args,
        env=_child_env(dsn),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(source), timeout=60)
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    assert process.returncode is not None
    return process.returncode, stdout, stderr


async def _check_child_database(dsn: str) -> None:
    # Сверяем адрес без соединения и без вывода реквизитов.
    url = make_url(dsn)
    assert url.database
    expected = [url.drivername, url.host, url.port, url.database]
    probe = (
        "import json, sys\n"
        "from backend.shared.database.base import engine\n"
        "u = engine.url\n"
        "target = [u.drivername, u.host, u.port, u.database]\n"
        "sys.exit(0 if target == json.load(sys.stdin) else 3)\n"
    )
    status, _, _ = await _python(["-c", probe], json.dumps(expected).encode(), dsn=dsn)
    assert status == 0, "Подключение дочернего процесса не совпало с тестовым стендом"


@pytest.mark.parametrize(
    "dsn",
    [
        "postgresql+asyncpg://first.example:5432/kpi_first_test",
        "postgresql+asyncpg://second.example:5544/kpi_second_test",
    ],
    ids=["first", "second"],
)
async def test_child_uses_passed_dsn(dsn: str, monkeypatch: pytest.MonkeyPatch) -> None:
    shared = "postgresql+asyncpg://shared.example:5433/shared_test"
    monkeypatch.setenv("STORAGE_DSN", shared)
    monkeypatch.setenv("DSN", shared)
    monkeypatch.setenv("TEST_DSN", shared)
    await _check_child_database(dsn)
    assert os.environ["STORAGE_DSN"] == shared
    assert os.environ["DSN"] == os.environ["TEST_DSN"] == shared


async def test_cli_from_stdin(session: AsyncSession) -> None:
    bind = session.bind
    assert bind is not None
    test_engine = bind.engine if isinstance(bind, AsyncConnection) else bind
    actual = test_engine.url
    url = make_url(TEST_DSN)
    assert (actual.drivername, actual.host, actual.port, actual.database) == (
        url.drivername,
        url.host,
        url.port,
        url.database,
    )
    await _check_child_database(TEST_DSN)
    source = await asyncio.to_thread(Path(kpi.__file__).read_bytes)
    args = ["-", "--from", "2026-12-01", "--to", "2026-12-27"]
    status, stdout, stderr = await _python(args, source, dsn=TEST_DSN)
    assert status == 0
    assert stderr == b""
    payload = json.loads(stdout)
    assert payload["period"] == {"from": "2026-12-01", "to": "2026-12-27"}
    assert [category["code"] for category in payload["categories"]] == [g.value for g in Group]
    assert b"@" not in stdout
    status, filtered, stderr = await _python(
        [*args, "--exclude", "agent:20,11"], source, dsn=TEST_DSN
    )
    assert status == 0
    assert stderr == b""
    for category in json.loads(filtered)["categories"]:
        ids = {item["result_id"] for item in category["items"] + category["reserve"]}
        assert 11 not in ids
        if category["code"] == "agent":
            assert 20 not in ids


@pytest.mark.parametrize(
    "address",
    [
        "a.b+tag@shop.example.test",
        '"Sales Team"@shop.example.test',
        r'"Sales \"Team\""@shop.example.test',
        "literal.user@[192.0.2.123]",
        "literal.user@[IPv6:2001:db8::123]",
        '"Sales Team"@[192.0.2.123]',
        '"Sales Team"@[IPv6:2001:db8::123]',
    ],
    ids=[
        "ordinary",
        "quoted-space",
        "quoted-escape",
        "literal-ipv4",
        "literal-ipv6",
        "quoted-literal-ipv4",
        "quoted-literal-ipv6",
    ],
)
async def test_export_omits_every_text_and_keeps_disjoint_tens(
    reader: AsyncSession, address: str, caplog: pytest.LogCaptureFixture
) -> None:
    contact = f"Пишите {address}, звоните +7 (495) 123-45-67"
    async with reader.begin():
        await reader.execute(
            text("INSERT INTO pg_temp.agent_settings (id, stage) VALUES (1, 'sales')")
        )
        await reader.execute(
            text(
                """INSERT INTO pg_temp.agent_drafts
                   (id, settings_id, reply_id, status, body, final_body, created_at)
                   SELECT i, 1, i, 'drafted', :contact, :contact, :at
                   FROM generate_series(1, 20) g(i)"""
            ),
            {"contact": contact, "at": AT},
        )
    caplog.clear()
    samples = await kpi.read_samples(reader)
    output = kpi.export_json(samples)
    assert contact not in repr(samples)
    assert address not in caplog.text
    assert "123-45-67" not in caplog.text
    assert "Пишите" not in output
    assert "звоните" not in output
    for row in (
        KpiRow(Group.SEGMENT_JUDGE, 1, AT, verdict=contact),
        KpiRow(Group.CLASSIFIER, 1, AT, kind=contact),
    ):
        with pytest.raises(ValueError, match=r"^Недопустимые метаданные результата KPI$") as error:
            kpi.export_json(kpi.select_samples([row]))
        assert contact not in str(error.value)
    assert "@" not in output
    assert "shop.example.test" not in output
    assert "literal.user" not in output
    assert "192.0.2.123" not in output
    assert "IPv6:" not in output
    assert "2001:db8" not in output
    assert "Sales" not in output
    assert "Team" not in output
    assert "495" not in output
    assert "123-45-67" not in output
    payload = json.loads(output)
    assert set(payload) == {"period", "categories"}
    assert len(payload["categories"]) == 5
    categories = {entry["code"]: entry for entry in payload["categories"]}
    agent = categories["agent"]
    assert set(agent) == {"code", "total", "step", "shortage", "items", "reserve"}
    assert all("title" not in entry for entry in payload["categories"])
    assert (agent["total"], agent["step"], agent["shortage"]) == (20, 2, 0)
    first = [item["result_id"] for item in agent["items"]]
    second = [item["result_id"] for item in agent["reserve"]]
    assert first == list(range(2, 21, 2))
    assert second == list(range(1, 20, 2))
    assert set(first).isdisjoint(second)
    for item in agent["items"] + agent["reserve"]:
        assert item == {
            "result_id": item["result_id"],
            "date": "2026-12-15",
            "verdict": None,
            "kind": None,
            "issues": ["not_sent"],
        }
    assert categories["classifier"]["shortage"] == 10
    assert categories["classifier"]["items"] == []
    assert categories["classifier"]["reserve"] == []
    assert not reader.in_transaction()
    async with reader.begin():
        original = await reader.scalar(text("SELECT body FROM pg_temp.agent_drafts WHERE id = 1"))
        assert original == contact


@pytest.mark.parametrize(
    "phone",
    [
        "+44 20 7946 0123",
        "8 (812) 312-34-56",
        "+971501234567",
        "123 4567",
        "+٩٧١ ٥٠ ١٢٣ ٤٥٦٧",
        "۰۲۱ ۱۲۳۴ ۵۶۷۸",
        "๐๘๑ ๒๓๔ ๕๖๗๘",
        "01\u00a099\u00a000\u00a012\u00a034",
        "+49\u200b30 1234 5678",
        "+123 456 789 012 345",
    ],
)
async def test_export_omits_international_numbers(
    reader: AsyncSession, phone: str, caplog: pytest.LogCaptureFixture
) -> None:
    await _seed(reader)
    before = kpi.export_json(await kpi.read_samples(reader))
    contact = f"PHONE_MARKER Тел. {phone}, далее"
    async with reader.begin():
        await reader.execute(
            text("UPDATE pg_temp.messages SET body = :body, subject = :subject"),
            {"body": contact, "subject": contact},
        )
        stored = await reader.execute(
            text("SELECT body, subject FROM pg_temp.messages WHERE id = 10")
        )
        assert stored.one() == (contact, contact)
    caplog.clear()
    after = kpi.export_json(await kpi.read_samples(reader))
    assert after == before
    assert phone not in after + caplog.text
    assert "PHONE_MARKER" not in after + caplog.text
    assert not reader.in_transaction()


async def test_synthetic_json_output(
    reader: AsyncSession, capsys: pytest.CaptureFixture[str]
) -> None:
    await _seed(reader)
    async with reader.begin():
        await reader.execute(
            text("UPDATE messages SET subject = :subject, body = :body WHERE id IN (10, 17)"),
            {"subject": "lead@example.test", "body": "Тел. +1 (212) 555-0199"},
        )
        await reader.execute(
            text("UPDATE replies SET raw_body = :body WHERE id = 1"),
            {"body": "Ответ hello@example.test, +44 20 7946 0123"},
        )
    status = await kpi._write_export(reader, frozenset(), kpi.DEFAULT_PERIOD)
    captured = capsys.readouterr()
    assert status == 0
    assert captured.err == ""
    assert "@" not in captured.out
    assert "example.test" not in captured.out
    assert re.search(r"555-0199|7946 0123", captured.out) is None
    data = json.loads(captured.out)
    categories = {entry["code"]: entry for entry in data["categories"]}
    first = categories["first_letter"]["items"][0]
    assert first == {
        "result_id": 10,
        "date": "2026-12-15",
        "verdict": None,
        "kind": None,
        "issues": [],
    }
    assert categories["classifier"]["items"][0] == {**first, "result_id": 1, "kind": "question"}
    assert categories["agent"]["items"][1] == {**first, "result_id": 20}
    assert categories["agent"]["items"][0]["issues"] == ["not_sent"]
    assert "Тел." not in captured.out
    assert "Ответ" not in captured.out
    for entry in data["categories"]:
        for item in entry["items"] + entry["reserve"]:
            assert set(item) == {"result_id", "date", "verdict", "kind", "issues"}
    assert not reader.in_transaction()


@pytest.mark.parametrize(
    ("statement", "missing"),
    [
        ("ALTER TABLE pg_temp.messages DROP COLUMN sent_at", "messages.sent_at"),
        ("DROP TABLE pg_temp.replies", "таблица replies"),
    ],
)
async def test_missing_schema_has_no_stdout(
    reader: AsyncSession,
    capsys: pytest.CaptureFixture[str],
    statement: str,
    missing: str,
) -> None:
    await _seed(reader)
    async with reader.begin():
        await reader.execute(text("SET search_path TO pg_temp, pg_catalog"))
        await reader.execute(text(statement))
    status = await kpi._write_export(reader, frozenset(), kpi.DEFAULT_PERIOD)
    captured = capsys.readouterr()
    assert status == 1
    assert captured.out == ""
    assert missing in captured.err
    assert "Автоматически" not in captured.err
    assert not reader.in_transaction()


async def test_cli_exclusions_on_seeded_rows(
    reader: AsyncSession, capsys: pytest.CaptureFixture[str]
) -> None:
    await _seed(reader)
    args = ["--from", "2026-12-01", "--to", "2026-12-27"]
    exclude, period = kpi._parse_args(args)
    status = await kpi._write_export(reader, exclude, period)
    before = capsys.readouterr()
    assert status == 0
    assert before.err == ""
    original = {entry["code"]: entry for entry in json.loads(before.out)["categories"]}
    assert [row["result_id"] for row in original["agent"]["items"]] == [24, 20]
    assert [row["result_id"] for row in original["followup"]["items"]] == [11, 12]
    assert original["agent"]["total"] == 2
    assert original["followup"]["total"] == 2

    exclude, period = kpi._parse_args([*args, "--exclude", "agent:20,11"])
    status = await kpi._write_export(reader, exclude, period)
    after = capsys.readouterr()
    assert status == 0
    assert after.err == ""
    filtered = {entry["code"]: entry for entry in json.loads(after.out)["categories"]}
    assert [row["result_id"] for row in filtered["agent"]["items"]] == [24]
    assert [row["result_id"] for row in filtered["followup"]["items"]] == [12]
    for code in ("agent", "followup"):
        assert filtered[code]["total"] == 1
        assert filtered[code]["shortage"] == 9
        assert filtered[code]["reserve"] == []
    for code in ("segment_judge", "first_letter", "classifier"):
        assert filtered[code] == original[code]
    assert not reader.in_transaction()


async def test_one_day_period_and_exclusions(reader: AsyncSession) -> None:
    await _seed(reader)
    period = kpi.Period(AT, AT + timedelta(days=1))
    samples = await kpi.read_samples(reader, kpi.parse_exclusions(["agent:20,11"]), period)
    assert _ids(samples[Group.SEGMENT_JUDGE].primary) == []
    assert _ids(samples[Group.FIRST_LETTER].primary) == [10]
    assert _ids(samples[Group.FOLLOWUP].primary) == [12]
    assert _ids(samples[Group.AGENT].primary) == []
    assert samples[Group.AGENT].excluded == 1
    payload = json.loads(kpi.export_json(samples, period))
    assert payload["period"] == {"from": "2026-12-15", "to": "2026-12-15"}


def test_reversed_period_is_rejected(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as caught:
        kpi.main(["--from", "2026-12-27", "--to", "2026-12-01"])
    assert caught.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "период" in captured.err
