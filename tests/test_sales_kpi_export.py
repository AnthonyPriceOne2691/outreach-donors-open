"""Строка 33. Синтетическая проверка отбора и транзакции PostgreSQL."""

from __future__ import annotations

import asyncio
import json
import re
import sys
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from backend.features.core.domain import DraftStatus, Stage
from backend.features.core.models.agent import AgentDraftModel
from backend.features.core.models.outreach import MessageModel
from backend.features.sales import kpi_export as kpi
from backend.features.sales.kpi_export import Group, KpiRow
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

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
    draft = AgentDraftModel(
        id=1,
        created_at=AT,
        status=DraftStatus.SENT,
        reply_id=2,
        sent_message_id=3,
        decided_by="autopilot",
        body="Черновик",
        final_body="Итог",
    )
    message = MessageModel(id=3, answers_reply_id=2, sent_at=AT, body="Факт")
    row = kpi._agent_row(draft, message, Stage.SALES)
    assert row is not None
    assert (row.draft, row.final_body, row.actual_letter) == ("Черновик", "Итог", "Факт")
    assert row.issues == ("Итог решения отличается от отправленного письма",)
    message.answers_reply_id = 99
    wrong = kpi._agent_row(draft, message, Stage.SALES)
    assert wrong is not None
    assert wrong.actual_letter is None
    assert wrong.issues == ("Не подтверждена связь с ответом продаж",)
    message.answers_reply_id = 2
    for stage in (Stage.DONORS, None):
        other = kpi._agent_row(draft, message, stage)
        assert other is not None
        assert other.actual_letter is None
        assert other.issues == ("Не подтверждена связь с ответом продаж",)
    message.sent_at = kpi.STOP
    late = kpi._agent_row(draft, message, Stage.SALES)
    assert late is not None
    assert late.actual_letter is None
    assert late.issues == ("Отправка к контрольной дате не подтверждена",)
    missing = kpi._agent_row(draft, None, None)
    assert missing is not None
    assert missing.actual_letter is None
    assert missing.issues == ("Нет связанного письма",)
    draft.decided_by = "operator@example.test"
    assert kpi._agent_row(draft, message, Stage.SALES) is None
    draft.decided_by = None
    assert kpi._agent_row(draft, message, Stage.SALES) is None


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
    assert samples[Group.SEGMENT_JUDGE].primary[0].site == "sample.example"
    assert samples[Group.FIRST_LETTER].primary[0].letter == "Первое"
    assert samples[Group.FOLLOWUP].primary[1].step == 2
    assert samples[Group.CLASSIFIER].primary[0].kind == "question"
    assert samples[Group.AGENT].primary[1].actual_letter == "Автоматически"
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


async def _python(args: list[str], source: bytes) -> tuple[int, bytes, bytes]:
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        *args,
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


async def test_cli_from_stdin(session: AsyncSession) -> None:
    # Сначала сверяем адрес тестового стенда без соединения и без вывода реквизитов.
    bind = session.bind
    assert bind is not None
    test_engine = bind.engine if isinstance(bind, AsyncConnection) else bind
    url = test_engine.url
    expected = [url.drivername, url.host, url.port, url.database]
    probe = (
        "import json, sys\n"
        "from backend.shared.database.base import engine\n"
        "u = engine.url\n"
        "target = [u.drivername, u.host, u.port, u.database]\n"
        "sys.exit(0 if target == json.load(sys.stdin) else 3)\n"
    )
    status, _, _ = await _python(["-c", probe], json.dumps(expected).encode())
    assert status == 0, "Подключение дочернего процесса не совпало с тестовым стендом"
    source = await asyncio.to_thread(Path(kpi.__file__).read_bytes)
    args = ["-", "--from", "2026-12-01", "--to", "2026-12-27"]
    status, stdout, stderr = await _python(args, source)
    assert status == 0
    assert stderr == b""
    payload = json.loads(stdout)
    assert payload["period"] == {"from": "2026-12-01", "to": "2026-12-27"}
    assert [category["code"] for category in payload["categories"]] == [g.value for g in Group]
    assert b"@" not in stdout
    status, filtered, stderr = await _python([*args, "--exclude", "agent:20,11"], source)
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
def test_export_masks_every_text_and_keeps_disjoint_tens(address: str) -> None:
    contact = f"Пишите {address}, звоните +7 (495) 123-45-67"
    hidden = "Пишите [адрес], звоните [телефон]"
    rows = [
        KpiRow(
            Group.AGENT,
            key,
            AT,
            verdict=contact,
            kind=contact,
            issues=(contact,),
            site=contact,
            subject=contact,
            letter=contact,
            reply=contact,
            draft=contact,
            final_body=contact,
            actual_letter=contact,
        )
        for key in range(1, 21)
    ]
    output = kpi.export_json(kpi.select_samples(rows))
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
    assert set(agent) == {"code", "title", "total", "step", "shortage", "items", "reserve"}
    assert agent["title"]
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
            "verdict": hidden,
            "kind": hidden,
            "issues": [hidden],
            "site": hidden,
            "subject": hidden,
            "letter": hidden,
            "reply": hidden,
            "draft": hidden,
            "final_body": hidden,
            "actual_letter": hidden,
        }
    assert categories["classifier"]["shortage"] == 10
    assert categories["classifier"]["items"] == []
    assert categories["classifier"]["reserve"] == []
    assert rows[0].draft == contact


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
def test_mask_international_numbers(phone: str) -> None:
    assert kpi._mask(f"Тел. {phone}, далее") == "Тел. [телефон], далее"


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
    assert first["subject"] == "[адрес]"
    assert first["letter"] == "Тел. [телефон]"
    assert first["reply"] is None
    assert categories["classifier"]["items"][0]["reply"] == "Ответ [адрес], [телефон]"
    assert categories["agent"]["items"][1]["actual_letter"] == "Тел. [телефон]"
    assert not reader.in_transaction()


@pytest.mark.parametrize(
    ("statement", "missing"),
    [
        ("ALTER TABLE pg_temp.messages DROP COLUMN subject", "messages.subject"),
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
