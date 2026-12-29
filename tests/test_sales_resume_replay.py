"""№2531, строка 56. Прогноз и поминутный проход одной очереди продаж без сети.

Снимок команды содержит те же номера и сроки, что тестовая транзакция.
После чтения в исходной транзакции работают оба штатных прохода отправки.
Первое письмо узнаём по номеру, новую строку добивки — по диалогу и шагу.
"""

from __future__ import annotations

import socket
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, time, timedelta
from pathlib import Path

import pytest
from backend.config import outreach as cfg
from backend.config import sales as sales_cfg
from backend.features.core.domain import MessageStatus
from backend.features.core.models.outreach import MessageModel
from backend.features.letters import followups
from backend.features.sales import (
    autosend,
    autosend_window,
    chain,
    chain_text,
    letter,
    queue,
    resume_day,
    resume_queue,
    resume_reasons,
)
from backend.features.sales.models import SalesLeadModel, SalesThreadModel
from backend.features.sales.resume_reasons import Reason
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession
from tests import test_sales_resume_queue as cli
from tests import test_sales_resume_rows as sample
from tests import test_sales_send_world as w
from tests.test_sales_send import _seen, _transports

connection = cli.connection
START = sample.NOW.replace(hour=0)
END = START + timedelta(days=1)
ZONES = ("Asia/Tokyo", "Asia/Bangkok", "Asia/Dubai", "Europe/Berlin", "America/New_York")
Key = tuple[int, int]
Delivery = tuple[int, int, int, int]


@dataclass
class Queue:
    boxes: dict[str, int] = field(default_factory=dict)
    threads: dict[int, int] = field(default_factory=dict)
    addresses: dict[Key, str] = field(default_factory=dict)
    reasons: dict[Key, Reason] = field(default_factory=dict)

    def key(self, number: int, step: int) -> Key:
        return (self.threads[number] if step else number, step)


def _settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sales_cfg, "AUTOSEND", True)
    monkeypatch.setattr(sales_cfg, "SEND_DAYS", frozenset(range(5)))
    monkeypatch.setattr(sales_cfg, "SEND_OPENS", time(9))
    monkeypatch.setattr(sales_cfg, "SEND_CLOSES", time(17))
    monkeypatch.setattr(cfg, "direction_limit", lambda stage: 40)
    monkeypatch.setattr(cfg, "direction_unread", lambda stage: None)
    monkeypatch.setattr(cfg, "FOLLOWUP_PER_SENDER_PER_DAY", 3)
    monkeypatch.setattr(cfg, "FOLLOWUP_PER_SENDER_PER_HOUR", 2)
    monkeypatch.setattr(cfg, "FOLLOWUP_GAP_MIN", 15)


async def _prepare(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Queue:
    world = await w.world(session, monkeypatch)
    _settings(monkeypatch)
    boxes = [world.sales_box]
    for index in range(1, 8):
        boxes.append(await w.mailbox(session, f"box{index}@d{index}.example.test"))
    for box in boxes:
        box.daily_cap = 5
        box.warmup_started_at = None
        box.warmup_first_sent_at = None
    result = Queue(boxes={box.email: box.id for box in boxes})
    assert len(result.boxes) == 8
    leads = []
    for number in range(60):
        email = f"lead{number}@company{number}.example.test"
        lead = await w.lead(session, world.hypothesis_id, email)
        if number < 40:
            lead.timezone = ZONES[number // 8]
        else:
            lead.timezone = "Europe/Berlin" if number < 56 else "America/New_York"
        lead.updated_at = sample.BEFORE
        leads.append(lead)
    await session.flush()
    built = await queue.build(
        session, w.CorridorRewriter(), hypothesis_id=world.hypothesis_id, limit=60
    )
    assert built.stopped is None
    assert built.prepared == 60, built.waiting
    statement = (
        select(MessageModel, SalesThreadModel)
        .join(SalesThreadModel, SalesThreadModel.thread_id == MessageModel.thread_id)
        .where(MessageModel.campaign_id == built.campaign_id, MessageModel.step == 0)
        .order_by(SalesThreadModel.lead_id)
    )
    rows = (await session.execute(statement)).tuples().all()
    assert len(rows) == 60
    for number, (msg, link) in enumerate(rows):
        lead = leads[number]
        assert link.lead_id == lead.id
        assert link.chain_version
        assert msg.thread_id == link.thread_id
        assert msg.status is MessageStatus.QUEUED
        assert msg.domain_id == lead.domain_id
        host = f"company{number}.example.test"
        assert msg.idempotency_key == letter.key(host, lead.email, 0)
        msg.created_at = sample.BEFORE
        result.threads[msg.id] = link.thread_id
        later = number >= 40
        reason = Reason.READY
        if later:
            index = number - 40
            msg.status = MessageStatus.SENT
            msg.sent_at = sample.BEFORE
            msg.sender_id = boxes[index % 8].id
            msg.internet_message_id = f"<original-{number}@resume.example.test>"
            # У первых двух групп один и тот же набор ящиков. Вторая ждёт паузу.
            minutes = (600, 605, 1140)[index // 8]
            msg.next_action_at = START + timedelta(minutes=minutes)
        elif number == 38:
            lead.verification_status = "hunter:unknown"
            reason = Reason.CHECK
        elif number == 39:
            lead.country = None
            lead.timezone = None
            reason = Reason.ZONE
        if reason is not Reason.READY:
            lead.updated_at = sample.BEFORE + timedelta(minutes=1)
        msg.updated_at = sample.OVERDUE
        key = result.key(msg.id, int(later))
        result.addresses[key] = lead.email
        result.reasons[key] = reason
    await session.flush()
    assert len(result.threads) == len(result.addresses) == 60
    assert Counter(step for _, step in result.addresses) == {0: 40, 1: 20}
    return result


async def _forecast(
    session: AsyncSession,
    conn: AsyncConnection,
    data: Queue,
    path: Path,
    capsys: pytest.CaptureFixture[str],
) -> tuple[Counter[Delivery], dict[Key, Reason]]:
    before = await sample._snapshot(session)
    await cli._copy(session, conn)
    await cli._run(conn, ["--date", START.isoformat(), "--output", str(path)])
    output = capsys.readouterr()
    assert output.err == ""
    assert "Ожидают первых — 40, добивок — 20" in output.out
    assert "Готово — 58" in output.out
    assert "Первый день — первых 38, добивок 20" in output.out
    for reason in (Reason.CHECK, Reason.ZONE):
        assert f"{reason.value} — 1, шаг 0." in output.out
    rows = cli._rows(path)
    reasons = {data.key(int(row[0]), int(row[3])): Reason(row[4]) for row in rows}
    assert len(rows) == len(reasons) == 60
    assert reasons == data.reasons
    decisions, day = await resume_queue._read(START, None)
    assert {data.key(d.row.message_id, d.row.step): d.reason for d in decisions} == reasons
    assert day == await resume_day.plan(session, now=START)
    assert day.blocked is None
    assert (day.first, day.followups) == (38, 20)
    assert await sample._snapshot(session) == before
    expected: Counter[Delivery] = Counter()
    for item in day.letters:
        assert START <= item.at < END
        key = data.key(item.row.message_id, item.row.step)
        assert reasons[key] is Reason.READY
        expected[(*key, item.sender_id, item.at.astimezone(UTC).hour)] += 1
    assert {box for _, _, box, _ in expected} == set(data.boxes.values())
    planned = Counter((n, step) for n, step, _, _ in expected.elements())
    ready = Counter(key for key, reason in reasons.items() if reason is Reason.READY)
    assert planned == ready
    return expected, reasons


def _forbidden(*args: object, **kwargs: object) -> None:
    pytest.fail("Поминутный проход попытался подключиться к сети")


async def _replay(session: AsyncSession, data: Queue) -> Counter[Delivery]:
    source = _transports()
    firsts: Counter[Delivery] = Counter()
    later = 0
    with pytest.MonkeyPatch.context() as guard:
        guard.setattr(socket, "getaddrinfo", _forbidden)
        guard.setattr(socket.socket, "connect", _forbidden)
        guard.setattr(socket.socket, "connect_ex", _forbidden)
        for minute in range(24 * 60):
            at = START + timedelta(minutes=minute)
            result = await autosend.run(session, source, now=at)
            assert result.refused == {}, f"Минута {minute}, {at.isoformat()}, {result.refused}"
            for number, email in result.sent.items():
                firsts[(number, 0, data.boxes[email], at.hour)] += 1
            report = await followups.send_due(session, transport=source, limit=20, now=at)
            assert (report.unknown, report.stopped) == (0, 0), (at, report)
            later += report.sent
    actual: Counter[Delivery] = Counter()
    statement = (
        select(MessageModel)
        .where(MessageModel.sent_at >= START)
        .execution_options(populate_existing=True)
    )
    for msg in await session.scalars(statement):
        assert msg.status is MessageStatus.SENT
        assert msg.sent_at is not None
        assert msg.sent_at < END
        assert msg.sender_id is not None
        assert msg.thread_id is not None
        number = msg.id if msg.step == 0 else msg.thread_id
        actual[(number, msg.step, msg.sender_id, msg.sent_at.astimezone(UTC).hour)] += 1
    assert firsts == Counter(item for item in actual.elements() if item[1] == 0)
    assert later == sum(step > 0 for _, step, _, _ in actual.elements())
    assert Counter(item.to for item in _seen(source)) == Counter(
        data.addresses[(number, step)] for number, step, _, _ in actual.elements()
    )
    return actual


async def _outcomes(session: AsyncSession, actual: Counter[Delivery]) -> dict[Key, Reason]:
    outcomes = {(number, step): Reason.READY for number, step, _, _ in actual}
    assert len(outcomes) == sum(actual.values())
    waiting = await autosend_window.in_window(session, END - timedelta(minutes=1))
    assert (waiting.held, waiting.zoneless, waiting.ids) == (1, 1, ())
    statement = (
        select(MessageModel, SalesLeadModel)
        .join(SalesThreadModel, SalesThreadModel.thread_id == MessageModel.thread_id)
        .join(SalesLeadModel, SalesLeadModel.id == SalesThreadModel.lead_id)
        .where(MessageModel.status == MessageStatus.QUEUED)
    )
    pending = (await session.execute(statement)).tuples().all()
    assert len(pending) == 2
    for msg, lead in pending:
        assert msg.step == 0
        assert msg.sent_at is None
        assert (msg.id, 0) not in outcomes
        if lead.verification_status == "hunter:unknown":
            outcomes[(msg.id, 0)] = Reason.CHECK
        else:
            assert lead.timezone is None
            assert lead.country is None
            outcomes[(msg.id, 0)] = Reason.ZONE
    return outcomes


async def test_resume_matches_every_minute_of_first_day(
    session: AsyncSession,
    connection: AsyncConnection,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    data = await _prepare(session, monkeypatch)
    expected, reasons = await _forecast(session, connection, data, tmp_path / "day.csv", capsys)
    actual = await _replay(session, data)
    difference = {"нет в проходах": expected - actual, "сверх плана": actual - expected}
    assert actual == expected, difference
    assert await _outcomes(session, actual) == reasons


async def test_two_days_carryover_in_message_order(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """№2563. При общем окне старшинство первых писем определяет номер."""
    world = await w.world(session, monkeypatch)
    _settings(monkeypatch)
    monkeypatch.setattr(sales_cfg, "AUTOSEND_GAP_MIN", 10)
    box = world.sales_box
    box.daily_cap = 2
    box.warmup_started_at = None
    box.warmup_first_sent_at = None
    box_id = box.id
    for index in range(5):
        lead = await w.lead(session, world.hypothesis_id, f"lead{index}@carry{index}.example.test")
        lead.timezone = "UTC"
        lead.updated_at = sample.BEFORE
    await session.flush()
    built = await queue.build(
        session, w.CorridorRewriter(), hypothesis_id=world.hypothesis_id, limit=5
    )
    assert built.stopped is None
    assert built.prepared == 5, built.waiting
    statement = (
        select(MessageModel)
        .where(MessageModel.campaign_id == built.campaign_id, MessageModel.step == 0)
        .order_by(MessageModel.id)
        .execution_options(populate_existing=True)
    )
    messages = list(await session.scalars(statement))
    numbers = [msg.id for msg in messages]
    assert len(numbers) == 5
    for index, msg in enumerate(messages):
        msg.created_at = sample.BEFORE + timedelta(minutes=5 - index)
        msg.updated_at = sample.OVERDUE
    await session.flush()
    source = _transports()
    monkeypatch.setattr(socket, "getaddrinfo", _forbidden)
    monkeypatch.setattr(socket.socket, "connect", _forbidden)
    monkeypatch.setattr(socket.socket, "connect_ex", _forbidden)
    for offset, start in enumerate((START, END)):
        pending = numbers[2 * offset :]
        decisions = await resume_reasons.reasons(session, now=start)
        firsts = [item for item in decisions if item.row.first]
        assert [item.row.message_id for item in firsts] == pending[::-1]
        assert all(item.reason is Reason.READY for item in firsts)
        day = await resume_day.plan(session, now=start, decisions=decisions)
        assert day.blocked is None
        plan = [item for item in day.letters if item.row.first]
        opening = start + timedelta(hours=9)
        waiting = await autosend_window.in_window(session, opening)
        assert waiting.ids == tuple(pending)
        sent = []
        for minute in range(24 * 60):
            at = start + timedelta(minutes=minute)
            result = await autosend.run(session, source, now=at)
            assert result.refused == {}, (at, result.details)
            assert result.unsure is None
            sent.extend(result.sent.items())
        assert sent == [(number, w.SALES_BOX) for number in pending[:2]]
        assert [item.row.message_id for item in plan] == [number for number, _ in sent]
        messages = list(await session.scalars(statement))
        by_id = {msg.id: msg for msg in messages}
        for item in plan:
            msg = by_id[item.row.message_id]
            assert msg.status is MessageStatus.SENT
            assert msg.sender_id == item.sender_id == box_id
            assert msg.sent_at is not None
            assert abs(msg.sent_at - item.at) <= timedelta(minutes=8)
        remaining = [msg.id for msg in messages if msg.status is MessageStatus.QUEUED]
        assert remaining == pending[2:]
        assert all(by_id[number].sent_at is None for number in remaining)
        last = start + timedelta(hours=16)
        facts = await autosend.facts(session, last)
        assert facts.waiting.ids == tuple(remaining)
        stop = facts.stop()
        assert stop is not None
        assert stop[0] is autosend.Stop.CAP
        after = await resume_reasons.reasons(session, now=last)
        reasons = {item.row.message_id: item.reason for item in after if item.row.first}
        assert reasons == dict.fromkeys(remaining, Reason.CAP)
        assert [item.message_id for item in _seen(source)] == numbers[: 2 * (offset + 1)]


async def _price(session: AsyncSession, amount: int) -> None:
    template = chain_text.step_template(
        step=1, language="en", subject=w.SUBJECT, body=f"{w.FIRST_BODY} Price ${amount}."
    )
    await chain.save(session, template, hypothesis_id=None, author="тест", author_id=None)
    await session.flush()


async def _priced_first(session: AsyncSession, world: w.World) -> tuple[int, str]:
    await _price(session, 25)
    lead = await w.lead(session, world.hypothesis_id, "price@offer.example.test")
    lead.updated_at = sample.BEFORE
    await session.flush()
    built = await queue.build(
        session, w.CorridorRewriter(), hypothesis_id=world.hypothesis_id, limit=1
    )
    assert built.stopped is None
    assert built.prepared == 1, built.waiting
    statement = select(MessageModel).where(MessageModel.campaign_id == built.campaign_id)
    [message] = await session.scalars(statement)
    assert message.status is MessageStatus.QUEUED
    assert message.step == 0
    assert message.body is not None
    assert "$25" in message.body
    message.created_at = sample.BEFORE
    message.updated_at = sample.OVERDUE
    await session.flush()
    return message.id, message.body


async def test_old_price_is_named_and_refused(
    session: AsyncSession,
    connection: AsyncConnection,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    world = await w.world(session, monkeypatch)
    _settings(monkeypatch)
    number, original = await _priced_first(session, world)
    [ready] = await resume_reasons.reasons(session, now=sample.NOW)
    assert ready.reason is Reason.READY
    assert (await resume_day.plan(session, now=sample.NOW)).first == 1
    await _price(session, 35)
    await cli._copy(session, connection)
    path = tmp_path / "price.csv"
    await cli._run(connection, cli._args(path))
    output = capsys.readouterr()
    assert output.err == ""
    assert "старая цена — 1, шаг 0." in output.out
    [row] = cli._rows(path)
    assert (row[0], row[3], row[4]) == (str(number), "0", Reason.PRICE.value)
    assert (await resume_day.plan(session, now=sample.NOW)).letters == ()
    assert (await autosend_window.in_window(session, sample.NOW)).ids == (number,)
    source = _transports()
    with pytest.MonkeyPatch.context() as guard:
        guard.setattr(socket, "getaddrinfo", _forbidden)
        guard.setattr(socket.socket, "connect", _forbidden)
        guard.setattr(socket.socket, "connect_ex", _forbidden)
        result = await autosend.run(session, source, now=sample.NOW)
        for outgoing in _seen(source):
            assert "$25" not in outgoing.body, outgoing.message_id
        assert result.sent == {}
        assert set(result.refused) == {number}
        assert result.refused[number]
        assert set(result.details) == {number}
        detail = result.details[number]
        assert f"Письмо №{number} не уходит" in detail
        assert Reason.PRICE.value in detail
        assert not list(_seen(source))
        message = await session.get(MessageModel, number, populate_existing=True)
        assert message is not None
        assert message.status is MessageStatus.QUEUED
        assert message.sent_at is None
        assert message.sender_id is None
        assert message.body == original
        # Цена снова совпадает. Тот же текст должен пройти штатную проверку.
        await _price(session, 25)
        later = sample.NOW + timedelta(hours=1)
        assert (await resume_day.plan(session, now=later)).first == 1
        accepted = await autosend.run(session, source, now=later)
        assert accepted.refused == {}
        assert accepted.sent == {number: w.SALES_BOX}
        [delivered] = _seen(source)
        assert delivered.message_id == number
        assert delivered.body == original


async def test_missing_first_template_keeps_priced_letter_queued(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = await w.world(session, monkeypatch)
    _settings(monkeypatch)
    number, original = await _priced_first(session, world)
    [ready] = await resume_reasons.reasons(session, now=sample.NOW)
    assert ready.row.message_id == number
    assert ready.reason is Reason.READY
    templates = await chain.rows(session, None)
    [first] = [item for item in templates if item.language == "en" and item.step == 1]
    assert first.active
    first.active = False
    await session.flush()
    current = await chain.of_set(session, None, "en")
    assert set(current.steps) == {2, 3}
    [waiting] = await resume_reasons.reasons(session, now=sample.NOW)
    assert waiting.row.message_id == number
    assert waiting.reason is Reason.UNKNOWN
    assert (await resume_day.plan(session, now=sample.NOW)).letters == ()
    assert (await autosend_window.in_window(session, sample.NOW)).ids == (number,)
    source = _transports()
    with pytest.MonkeyPatch.context() as guard:
        guard.setattr(socket, "getaddrinfo", _forbidden)
        guard.setattr(socket.socket, "connect", _forbidden)
        guard.setattr(socket.socket, "connect_ex", _forbidden)
        result = await autosend.run(session, source, now=sample.NOW)
    assert result.sent == {}
    assert set(result.refused) == {number}
    assert result.refused[number]
    assert set(result.details) == {number}
    detail = result.details[number]
    assert f"Письмо №{number} не уходит" in detail
    assert "цепочка писем продаж" in detail
    assert "не задана" in detail
    assert Reason.PRICE.value not in detail
    assert not list(_seen(source))
    message = await session.get(MessageModel, number, populate_existing=True)
    assert message is not None
    assert message.status is MessageStatus.QUEUED
    assert message.sent_at is None
    assert message.sender_id is None
    assert message.body == original
