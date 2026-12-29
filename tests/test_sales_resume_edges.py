"""№2563. Местный выходной и разгон после паузы на синтетической очереди продаж."""

from __future__ import annotations

import socket
from collections import Counter
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from backend.config import sales as sales_cfg
from backend.features.core.domain import MessageStatus
from backend.features.core.models.outreach import MessageModel
from backend.features.letters import followups
from backend.features.outreach import senders
from backend.features.sales import autosend, queue, resume_day, resume_reasons
from backend.features.sales.models import SalesThreadModel
from backend.features.sales.resume_reasons import Reason
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from tests import test_sales_resume_replay as replay
from tests import test_sales_send_world as w
from tests.test_sales_send import _seen, _transports

BEFORE = datetime(2026, 12, 16, 9, tzinfo=UTC)
RESUME = datetime(2027, 1, 12, 9, tzinfo=UTC)
SUNDAY = datetime(2027, 1, 10, 20, tzinfo=UTC)
MONDAY = datetime(2027, 1, 11, 14, tzinfo=UTC)
SECOND_BOX = "second@second.example.test"
TOLERANCE = timedelta(minutes=8)


@pytest.fixture
async def world(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> w.World:
    found = await w.world(session, monkeypatch)
    replay._settings(monkeypatch)
    monkeypatch.setattr(sales_cfg, "AUTOSEND_GAP_MIN", 4)
    monkeypatch.setattr(sales_cfg, "SEND_SPREAD_MIN", 30)
    monkeypatch.setattr(socket, "getaddrinfo", replay._forbidden)
    monkeypatch.setattr(socket.socket, "connect", replay._forbidden)
    monkeypatch.setattr(socket.socket, "connect_ex", replay._forbidden)
    return found


async def _build(
    session: AsyncSession, world: w.World, places: list[tuple[str | None, str]]
) -> list[MessageModel]:
    leads = []
    for index, (zone, country) in enumerate(places):
        lead = await w.lead(
            session,
            world.hypothesis_id,
            f"lead{index}@edge{index}.example.test",
            timezone=zone,
            country=country,
        )
        lead.updated_at = BEFORE - timedelta(days=1)
        leads.append(lead)
    await session.flush()
    built = await queue.build(
        session, w.CorridorRewriter(), hypothesis_id=world.hypothesis_id, limit=len(places)
    )
    assert built.stopped is None
    assert built.prepared == len(places), built.waiting
    statement = (
        select(MessageModel, SalesThreadModel.lead_id)
        .join(SalesThreadModel, SalesThreadModel.thread_id == MessageModel.thread_id)
        .where(MessageModel.campaign_id == built.campaign_id, MessageModel.step == 0)
        .order_by(SalesThreadModel.lead_id)
    )
    rows = (await session.execute(statement)).tuples().all()
    assert [lead_id for _, lead_id in rows] == [lead.id for lead in leads]
    messages = [msg for msg, _ in rows]
    for msg in messages:
        assert msg.status is MessageStatus.QUEUED
        msg.created_at = BEFORE - timedelta(hours=1)
        msg.updated_at = BEFORE - timedelta(minutes=1)
    await session.flush()
    return messages


async def _check_deliveries(
    session: AsyncSession, day: resume_day.Day, threads: dict[int, int | None]
) -> None:
    """Первое письмо сверяем по номеру, добивку — по исходному диалогу и шагу."""
    end = day.now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
    statement = (
        select(MessageModel)
        .where(MessageModel.sent_at >= day.now, MessageModel.sent_at < end)
        .execution_options(populate_existing=True)
    )
    actual = list(await session.scalars(statement))
    expected = {(threads[p.row.message_id], p.row.step): p for p in day.letters}
    assert len(expected) == len(day.letters) == len(actual)
    for msg in actual:
        assert msg.status is MessageStatus.SENT
        assert msg.thread_id is not None
        item = expected.pop((msg.thread_id, msg.step))
        if item.row.first:
            assert msg.id == item.row.message_id
        assert msg.sender_id == item.sender_id
        assert msg.sent_at is not None
        assert abs(msg.sent_at - item.at) <= TOLERANCE
    assert not expected


@pytest.mark.parametrize(
    ("east", "west"),
    [
        ((None, "nz"), ("America/New_York", "nz")),
        (("Pacific/Auckland", "us"), (None, "us")),
    ],
    ids=["страна-в-понедельник", "страна-в-воскресенье"],
)
async def test_local_weekend_firsts_and_followups(
    session: AsyncSession,
    world: w.World,
    east: tuple[str | None, str],
    west: tuple[str | None, str],
) -> None:
    """В одну минуту в Окленде понедельник 09:00, в Нью-Йорке воскресенье 15:00."""
    local_east = SUNDAY.astimezone(ZoneInfo("Pacific/Auckland"))
    local_west = SUNDAY.astimezone(ZoneInfo("America/New_York"))
    assert (local_east.weekday(), local_east.hour) == (0, 9)
    assert (local_west.weekday(), local_west.hour) == (6, 15)
    box = await w.mailbox(session, SECOND_BOX)
    box.daily_cap = 2
    messages = await _build(session, world, [west, east, west, east])
    west_first, east_first, west_due, east_due = messages
    threads = {msg.id: msg.thread_id for msg in messages}
    for index, msg in enumerate((west_due, east_due)):
        msg.status = MessageStatus.SENT
        msg.sender_id = box.id
        msg.sent_at = BEFORE
        msg.internet_message_id = f"<edge-{index}@edge.example.test>"
        msg.next_action_at = SUNDAY - timedelta(minutes=1 - index)
    await session.flush()
    decisions = await resume_reasons.reasons(session, now=SUNDAY)
    assert len(decisions) == 4
    assert all(item.reason is Reason.READY for item in decisions)
    day = await resume_day.plan(session, now=SUNDAY, decisions=decisions)
    assert day.blocked is None
    assert (day.first, day.followups) == (1, 1)
    assert {(p.row.message_id, p.row.step, p.sender_id, p.at) for p in day.letters} == {
        (east_first.id, 0, world.sales_box.id, SUNDAY),
        (east_due.id, 1, box.id, SUNDAY),
    }
    source = _transports()
    first = await autosend.run(session, source, now=SUNDAY)
    assert first.sent == {east_first.id: w.SALES_BOX}
    assert first.refused == {}
    later = await followups.send_due(session, transport=source, limit=5, now=SUNDAY)
    assert (later.sent, later.postponed, later.outside) == (1, 1, 1)
    assert (later.stopped, later.unknown) == (0, 0)
    await _check_deliveries(session, day, threads)
    await session.refresh(west_first)
    await session.refresh(west_due)
    assert west_first.status is MessageStatus.QUEUED
    assert west_first.sent_at is None
    due = west_due.next_action_at
    assert due is not None
    assert MONDAY <= due <= MONDAY + timedelta(minutes=30)
    assert [item.to for item in _seen(source)] == [
        "lead1@edge1.example.test",
        "lead3@edge3.example.test",
    ]
    assert _seen(source)[-1].in_reply_to == east_due.internet_message_id

    # Проверяем перенос по фактически записанному сроку со сдвигом прохода.
    tomorrow = await resume_day.plan(session, now=MONDAY.replace(hour=0))
    assert tomorrow.blocked is None
    assert (tomorrow.first, tomorrow.followups) == (1, 1)
    assert {(p.row.message_id, p.row.step, p.at) for p in tomorrow.letters} == {
        (west_first.id, 0, MONDAY),
        (west_due.id, 1, due),
    }
    first = await autosend.run(session, source, now=MONDAY)
    assert first.sent == {west_first.id: w.SALES_BOX}
    assert first.refused == {}
    later = await followups.send_due(session, transport=source, limit=5, now=due)
    assert (later.sent, later.postponed, later.stopped, later.unknown) == (1, 0, 0, 0)
    await _check_deliveries(session, tomorrow, threads)
    assert _seen(source)[-1].in_reply_to == west_due.internet_message_id
    assert Counter(item.to for item in _seen(source)) == Counter(
        f"lead{i}@edge{i}.example.test" for i in range(4)
    )


async def test_restart_and_continuously_enabled_box_after_december_pause(
    session: AsyncSession, world: w.World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """У обоих ящиков есть история 16 декабря. Заново включаем только один."""
    monkeypatch.setattr(senders, "WARMUP_STEPS", (1, 2, 3))
    monkeypatch.setattr(senders, "WARMUP_STEP_DAYS", 2)
    continuous = world.sales_box
    restarted = await w.mailbox(session, SECOND_BOX)
    for box in (continuous, restarted):
        box.daily_cap = 3
        senders.enable(box, now=BEFORE - timedelta(hours=1))
    messages = await _build(session, world, [("UTC", "gb")] * 7)
    numbers = sorted(msg.id for msg in messages)
    threads = {msg.id: msg.thread_id for msg in messages}
    history = _transports()
    original = await autosend.run(session, history, now=BEFORE)
    assert original.refused == {}
    assert original.sent == {numbers[0]: w.SALES_BOX, numbers[1]: SECOND_BOX}
    assert [item.message_id for item in _seen(history)] == numbers[:2]
    for box in (continuous, restarted):
        await session.refresh(box)
        assert box.warmup_first_sent_at is not None
        assert box.warmup_first_sent_at.date() == BEFORE.date()
    first_before = continuous.warmup_first_sent_at
    # Старые цепочки получат добивки отдельно от дневного лимита первых писем.
    for msg in messages:
        if msg.id in original.sent:
            msg.next_action_at = RESUME + timedelta(hours=1)
    senders.disable(restarted, "тестовая пауза", now=BEFORE + timedelta(hours=1))
    await session.flush()
    assert not restarted.enabled
    senders.enable(restarted, now=RESUME - timedelta(hours=1))
    await session.flush()
    assert restarted.warmup_first_sent_at is None
    assert continuous.warmup_first_sent_at == first_before
    assert senders.warmup_state(restarted, now=RESUME).allowance == 1
    assert senders.warmup_state(continuous, now=RESUME).allowance == 3
    day = await resume_day.plan(session, now=RESUME)
    assert day.blocked is None
    assert (day.first, day.followups) == (4, 2)
    assert day.quiet_full == (w.SALES_BOX,)
    firsts = [item for item in day.letters if item.row.first]
    assert [item.row.message_id for item in firsts] == numbers[2:6]
    assert Counter(item.sender_id for item in firsts) == {continuous.id: 3, restarted.id: 1}
    assert {(p.row.message_id, p.sender_id) for p in day.letters if not p.row.first} == {
        (numbers[0], continuous.id),
        (numbers[1], restarted.id),
    }
    source = _transports()
    actual = []
    followup_count = 0
    for minute in range(61):
        at = RESUME + timedelta(minutes=minute)
        result = await autosend.run(session, source, now=at)
        assert result.refused == {}, (at, result.details)
        assert result.unsure is None
        actual.extend(result.sent.items())
        report = await followups.send_due(session, transport=source, limit=5, now=at)
        assert (report.unknown, report.stopped, report.postponed) == (0, 0, 0)
        followup_count += report.sent
    assert actual == [
        (numbers[2], w.SALES_BOX),
        (numbers[3], SECOND_BOX),
        (numbers[4], w.SALES_BOX),
        (numbers[5], w.SALES_BOX),
    ]
    assert followup_count == 2
    await _check_deliveries(session, day, threads)
    delivered = [item.message_id for item in _seen(source)]
    assert len(delivered) == len(set(delivered)) == 6
    await session.refresh(continuous)
    await session.refresh(restarted)
    assert continuous.warmup_first_sent_at == first_before
    assert restarted.warmup_first_sent_at is not None
    assert restarted.warmup_first_sent_at.date() == RESUME.date()
    assert senders.warmup_state(restarted, now=RESUME).day == 1
    check = RESUME + timedelta(hours=2)
    stopped = await autosend.run(session, source, now=check)
    assert (stopped.sent, stopped.stop) == ({}, autosend.Stop.CAP)
    decisions = await resume_reasons.reasons(session, now=check)
    pending = [(d.row.message_id, d.reason) for d in decisions if d.row.first]
    assert pending == [(numbers[6], Reason.CAP)]
    assert [item.message_id for item in _seen(source)] == delivered
