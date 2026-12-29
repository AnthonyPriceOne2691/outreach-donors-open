"""Ручной расчёт остатка дня на восьми синтетических ящиках продаж."""

from __future__ import annotations

from collections import Counter
from datetime import datetime, time, timedelta

import pytest
from backend.config import outreach as cfg
from backend.config import sales as sales_cfg
from backend.features.core.models.outreach import SenderModel
from backend.features.core.window import Pace
from backend.features.outreach import senders
from backend.features.sales import resume_day, resume_reasons
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from tests import test_sales_resume_reasons as queue
from tests import test_sales_resume_rows as sample
from tests import test_sales_send_world as w

NOW = sample.NOW


@pytest.fixture
async def world(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> w.World:
    found = await w.world(session, monkeypatch)
    monkeypatch.setattr(sales_cfg, "AUTOSEND", True)
    monkeypatch.setattr(sales_cfg, "SEND_DAYS", frozenset(range(5)))
    monkeypatch.setattr(sales_cfg, "SEND_OPENS", time(9))
    monkeypatch.setattr(sales_cfg, "SEND_CLOSES", time(17))
    monkeypatch.setattr(cfg, "direction_limit", lambda stage: 40)
    monkeypatch.setattr(cfg, "direction_unread", lambda stage: None)
    monkeypatch.setattr(cfg, "FOLLOWUP_PER_SENDER_PER_DAY", 2)
    monkeypatch.setattr(cfg, "FOLLOWUP_PER_SENDER_PER_HOUR", 2)
    monkeypatch.setattr(cfg, "FOLLOWUP_GAP_MIN", 15)
    return found


async def _history(
    session: AsyncSession, world: w.World, number: int, box: SenderModel, at: datetime, step: int
) -> None:
    msg, _ = await queue._make(session, world, number, followup=True)
    msg.sender_id = box.id
    msg.sent_at = at
    msg.next_action_at = None
    msg.step = step


async def _eight(session: AsyncSession, world: w.World) -> list[SenderModel]:
    boxes = [world.sales_box]
    for index in range(1, 8):
        boxes.append(await w.mailbox(session, f"box{index}@d{index}.example.test"))
    for box in boxes:
        box.daily_cap = 2
        box.warmup_started_at = None
        box.warmup_first_sent_at = None
    senders.disable(boxes[2], "пауза", now=sample.BEFORE)
    boxes[3].warmup_started_at = sample.BEFORE
    morning = NOW - timedelta(hours=2)
    await _history(session, world, 100, boxes[4], morning, 0)
    await _history(session, world, 101, boxes[5], morning, 1)
    await _history(session, world, 102, boxes[5], morning, 2)
    await _history(session, world, 103, boxes[7], sample.BEFORE + timedelta(hours=1), 0)
    for number in range(16):
        await queue._make(session, world, number)
    for number, index in enumerate((0, 0, 0, 2, 5, 6), start=20):
        msg, _ = await queue._make(session, world, number, followup=True)
        msg.sender_id = boxes[index].id
    await session.flush()
    return boxes


async def test_eight_boxes_without_writes(
    session: AsyncSession, world: w.World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(senders, "WARMUP_STEPS", (1, 2, 4))
    boxes = await _eight(session, world)
    before = await sample._snapshot(session)
    statement = select(SenderModel.__table__).order_by(SenderModel.id)
    senders_before = (await session.execute(statement)).all()
    day = await resume_day.plan(session, now=NOW)
    assert day.blocked is None
    # Выключенный ящик даёт 0, новый и уже писавший сегодня — по 1.
    # Две утренние добивки пятого по индексу ящика оставляют ему оба первых.
    first = Counter(item.sender_id for item in day.letters if item.row.first)
    later = Counter(item.sender_id for item in day.letters if not item.row.first)
    assert [first[box.id] for box in boxes] == [2, 2, 0, 1, 1, 2, 2, 2]
    assert [later[box.id] for box in boxes] == [2, 0, 0, 0, 0, 0, 1, 0]
    assert (day.first, day.followups) == (12, 3)
    assert day.quiet_full == (boxes[0].email, boxes[6].email)
    assert len({item.row.message_id for item in day.letters}) == 15
    assert await resume_day.plan(session, now=NOW) == day
    weekend = await resume_day.plan(session, now=NOW + timedelta(days=4))
    assert (weekend.first, weekend.followups, weekend.quiet_full) == (0, 0, ())
    assert await sample._snapshot(session) == before
    assert (await session.execute(statement)).all() == senders_before
    assert not session.dirty


async def test_windows_due_and_no_new_supply(session: AsyncSession, world: w.World) -> None:
    now = NOW.replace(hour=16)
    closed, lead = await queue._make(session, world, 1)
    lead.timezone = "Europe/Berlin"
    lead.updated_at = sample.BEFORE
    closed.updated_at = sample.OVERDUE
    west, lead = await queue._make(session, world, 2)
    lead.timezone = "America/New_York"
    lead.updated_at = sample.BEFORE
    west.updated_at = sample.OVERDUE
    stale, _ = await queue._make(session, world, 3)
    stale.body = None
    future, _ = await queue._make(session, world, 4, followup=True)
    future.next_action_at = sample.FUTURE
    late, lead = await queue._make(session, world, 5, followup=True)
    lead.timezone = "America/New_York"
    late.next_action_at = now.replace(hour=22)
    due, lead = await queue._make(session, world, 6, followup=True)
    lead.timezone = "America/New_York"
    due.next_action_at = now.replace(hour=19)
    await session.flush()
    decisions = await resume_reasons.reasons(session, now=now)
    day = await resume_day.plan(session, now=now, decisions=decisions)
    assert (day.first, day.followups) == (1, 1)
    assert [item.row.message_id for item in day.letters] == [west.id, due.id]
    assert day.letters[1].at == now.replace(hour=19)
    assert day.quiet_full == ()


async def test_shared_direction_and_remaining_time(
    session: AsyncSession, world: w.World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cfg, "direction_limit", lambda stage: 2)
    await w.mailbox(session, "other@alternate.example.test")
    for number in range(4):
        await queue._make(session, world, number)
    await session.flush()
    day = await resume_day.plan(session, now=NOW)
    assert day.first == 2
    assert day.followups == 0
    end = NOW.replace(hour=16)
    almost = await resume_day.plan(session, now=end - timedelta(seconds=1))
    assert almost.first == 0


async def test_hourly_limit_and_running_pause(
    session: AsyncSession, world: w.World, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = NOW.replace(hour=15, minute=55)
    monkeypatch.setattr(cfg, "FOLLOWUP_PER_SENDER_PER_HOUR", 1)
    await _history(session, world, 10, world.sales_box, now - timedelta(minutes=20), 1)
    await queue._make(session, world, 11, followup=True)
    await session.flush()
    assert (await resume_day.plan(session, now=now)).followups == 0
    monkeypatch.setattr(cfg, "FOLLOWUP_PER_SENDER_PER_HOUR", 2)
    await _history(session, world, 12, world.sales_box, now - timedelta(seconds=1), 0)
    await session.flush()
    assert (await resume_day.plan(session, now=now)).followups == 0
    monkeypatch.setattr(cfg, "FOLLOWUP_GAP_MIN", 0)
    assert (await resume_day.plan(session, now=now)).followups == 1


async def test_hourly_cap_postpones_from_attempt(
    session: AsyncSession, world: w.World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cfg, "FOLLOWUP_PER_SENDER_PER_HOUR", 1)
    now = NOW.replace(hour=15, minute=30)
    previous = NOW.replace(hour=14, minute=40)
    await _history(session, world, 30, world.sales_box, previous, 1)
    pending, lead = await queue._make(session, world, 31, followup=True)
    lead.timezone = "Europe/Berlin"
    await session.flush()
    before = await sample._snapshot(session)
    # В Берлине окно закрывается в 16:00 UTC. Повтор возможен только в 16:30.
    day = await resume_day.plan(session, now=now)
    assert day.blocked is None
    assert day.followups == 0
    assert day.letters == ()
    monkeypatch.setattr(sales_cfg, "SEND_CLOSES", time(18))
    extended = await resume_day.plan(session, now=now)
    assert extended.followups == 1
    [letter] = extended.letters
    assert letter.row.message_id == pending.id
    assert letter.sender_id == world.sales_box.id
    assert letter.at == NOW.replace(hour=16, minute=30)
    assert await sample._snapshot(session) == before


async def test_first_gap_is_shared_between_zones(session: AsyncSession, world: w.World) -> None:
    for number, zone in enumerate(("Europe/Berlin", "Europe/Paris", "America/New_York")):
        msg, lead = await queue._make(session, world, number)
        lead.timezone = zone
        lead.updated_at = sample.BEFORE
        msg.updated_at = sample.OVERDUE
    await session.flush()
    now = NOW.replace(hour=15, minute=40)
    decisions = await resume_reasons.reasons(session, now=now)
    frame = resume_day.window.SendWindow(frozenset(range(5)), time(9), time(17))
    slots = await resume_day._slots(session, now, frame, decisions)
    today = await resume_day._today(session, now)
    letters = resume_day._firsts(slots, today, Pace(timedelta(minutes=15)))
    assert [item.at for item in letters] == [now, now + timedelta(minutes=15)]
    assert [item.row.message_id for item in letters] == [
        decisions[0].row.message_id,
        decisions[2].row.message_id,
    ]


async def test_postponed_attempt_does_not_reserve_last_place(
    session: AsyncSession, world: w.World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cfg, "FOLLOWUP_PER_SENDER_PER_HOUR", 1)
    now = NOW.replace(hour=15, minute=30)
    previous = NOW.replace(hour=14, minute=40)
    await _history(session, world, 40, world.sales_box, previous, 1)
    west, lead = await queue._make(session, world, 41, followup=True)
    lead.timezone = "America/New_York"
    west.next_action_at = now
    berlin, lead = await queue._make(session, world, 42, followup=True)
    lead.timezone = "Europe/Berlin"
    berlin.next_action_at = NOW.replace(hour=15, minute=45)
    await session.flush()
    before = await sample._snapshot(session)
    decisions = await resume_reasons.reasons(session, now=now)
    assert [item.row.message_id for item in decisions] == [west.id, berlin.id]
    assert all(item.reason is resume_reasons.Reason.READY for item in decisions)
    day = await resume_day.plan(session, now=now, decisions=decisions)
    assert (day.first, day.followups) == (0, 1)
    [letter] = day.letters
    assert letter.row.message_id == berlin.id
    assert letter.sender_id == world.sales_box.id
    assert letter.at == NOW.replace(hour=15, minute=45)
    assert await sample._snapshot(session) == before


async def test_lost_zone_and_link_after_classification(
    session: AsyncSession, world: w.World
) -> None:
    _, lead = await queue._make(session, world, 50)
    unlinked, _ = await queue._make(session, world, 51)
    decisions = await resume_reasons.reasons(session, now=NOW)
    assert len(decisions) == 2
    assert all(item.reason is resume_reasons.Reason.READY for item in decisions)
    lead.timezone = None
    lead.country = None
    unlinked.thread_id = None
    await session.flush()
    day = await resume_day.plan(session, now=NOW, decisions=decisions)
    assert day.blocked is None
    assert day.letters == ()


async def test_pick_refuses_after_cap_reduction(session: AsyncSession, world: w.World) -> None:
    world.sales_box.daily_cap = 2
    await _history(session, world, 60, world.sales_box, NOW - timedelta(hours=2), 0)
    await queue._make(session, world, 61)
    await session.flush()
    decisions = await resume_reasons.reasons(session, now=NOW)
    frame = resume_day.window.SendWindow(frozenset(range(5)), time(9), time(17))
    [slot] = await resume_day._slots(session, NOW, frame, decisions)
    today = await resume_day._today(session, NOW)
    assert today.left.total() == 1
    plan = resume_day._First(today, timedelta(minutes=15))
    # Остаток рассчитан до снижения лимита. Выбор заново проверяет текущий кап.
    world.sales_box.daily_cap = 1
    assert plan.take(slot) is None
    assert plan.sent[world.sales_box.id] == 1
    assert not plan.used
    assert not plan.free


async def test_future_first_does_not_delay_followup(session: AsyncSession, world: w.World) -> None:
    first, lead = await queue._make(session, world, 70)
    lead.timezone = "America/New_York"
    lead.updated_at = sample.BEFORE
    first.updated_at = sample.OVERDUE
    follow, lead = await queue._make(session, world, 71, followup=True)
    lead.timezone = "Europe/Berlin"
    await session.flush()
    day = await resume_day.plan(session, now=NOW)
    assert (day.first, day.followups) == (1, 1)
    assert [(item.row.message_id, item.at) for item in day.letters] == [
        (follow.id, NOW),
        (first.id, NOW.replace(hour=14)),
    ]
    assert {item.sender_id for item in day.letters} == {world.sales_box.id}


async def test_disconnected_sales_has_no_plan(
    session: AsyncSession, world: w.World, monkeypatch: pytest.MonkeyPatch
) -> None:
    await queue._make(session, world, 80)
    assert (await resume_day.plan(session, now=NOW)).first == 1
    monkeypatch.setattr(sales_cfg, "ENABLED", False)
    day = await resume_day.plan(session, now=NOW)
    assert day.blocked
    assert day.letters == ()
    assert day.quiet_full == ()


async def test_followup_box_disabled_after_classification(
    session: AsyncSession, world: w.World
) -> None:
    pending, _ = await queue._make(session, world, 90, followup=True)
    await w.mailbox(session, "other@alternate.example.test")
    await session.flush()
    decisions = await resume_reasons.reasons(session, now=NOW)
    [decision] = decisions
    assert decision.reason is resume_reasons.Reason.READY
    assert decision.row.message_id == pending.id
    assert not decision.row.first
    active = await resume_day.plan(session, now=NOW, decisions=decisions)
    [letter] = active.letters
    assert letter.row.message_id == pending.id
    assert letter.sender_id == world.sales_box.id

    senders.disable(world.sales_box, "пауза после классификации", now=NOW)
    await session.flush()
    before = await sample._snapshot(session)
    statement = select(SenderModel.__table__).order_by(SenderModel.id)
    senders_before = (await session.execute(statement)).all()
    day = await resume_day.plan(session, now=NOW, decisions=decisions)
    assert day.blocked is None
    assert day.followups == 0
    assert day.letters == ()
    assert day.quiet_full == ()
    assert not session.dirty
    assert await sample._snapshot(session) == before
    assert (await session.execute(statement)).all() == senders_before


async def test_empty_and_naive_time(session: AsyncSession, world: w.World) -> None:
    day = await resume_day.plan(session, now=NOW)
    assert (day.first, day.followups, day.quiet_full) == (0, 0, ())
    with pytest.raises(ValueError, match="часовой пояс"):
        await resume_day.plan(session, now=NOW.replace(tzinfo=None))
