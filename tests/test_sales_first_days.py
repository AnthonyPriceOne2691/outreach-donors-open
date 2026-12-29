"""№2679. Окно старшего письма открывается во время паузы единственного ящика.

Двое суток с настоящими проходами первых писем и добивок. На вторые
UTC-сутки прогноз строится заново по остатку той же очереди.
"""

from __future__ import annotations

import socket
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from time import monotonic

import pytest
from backend.config import sales as sales_cfg
from backend.features.core.domain import MessageStatus
from backend.features.core.models.outreach import MessageModel
from backend.features.letters import followups
from backend.features.sales import autosend, autosend_window, queue, resume_day, resume_reasons
from backend.features.sales.models import SalesLeadModel, SalesThreadModel
from backend.features.sales.resume_reasons import Reason
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from tests import test_sales_resume_replay as replay
from tests import test_sales_resume_rows as sample
from tests import test_sales_send_world as w
from tests.test_sales_send import _seen, _transports

START = replay.START.replace(hour=9, minute=55)
MIDNIGHT = replay.START + timedelta(days=1)
END = START + timedelta(hours=48)
Delivery = tuple[int, int, int, datetime]


@dataclass(frozen=True)
class Scenario:
    numbers: tuple[int, ...]
    leads: tuple[int, ...]
    box: int
    addresses: dict[int, str]


def _clock() -> Iterator[datetime]:
    """Часовые проходы и минутные проходы у границ местных окон."""
    moments = {START + timedelta(hours=i) for i in range(48)}
    for day in range(3):
        base = replay.START + timedelta(days=day)
        moments.update(base + timedelta(hours=h) for h in range(24))
        for hour in (9, 10, 16, 17):
            edge = base + timedelta(hours=hour)
            moments.update(edge + timedelta(minutes=m) for m in range(-5, 11))
    yield from sorted(at for at in moments if START <= at < END)


async def _prepare(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Scenario:
    world = await w.world(session, monkeypatch)
    replay._settings(monkeypatch)
    monkeypatch.setattr(sales_cfg, "SEND_OPENS", time(10))
    monkeypatch.setattr(sales_cfg, "AUTOSEND_GAP_MIN", 10)
    monkeypatch.setattr(autosend, "SPREAD", 0.0)
    box = world.sales_box
    box.daily_cap = 2
    box.warmup_started_at = None
    box.warmup_first_sent_at = None
    for number in range(5):
        email = f"lead{number}@firstdays{number}.example.test"
        lead = await w.lead(session, world.hypothesis_id, email)
        lead.timezone = "UTC"
        lead.updated_at = sample.BEFORE
    await session.flush()
    built = await queue.build(
        session, w.CorridorRewriter(), hypothesis_id=world.hypothesis_id, limit=5
    )
    assert built.stopped is None
    assert built.prepared == 5, built.waiting
    statement = (
        select(MessageModel, SalesLeadModel)
        .join(SalesThreadModel, SalesThreadModel.thread_id == MessageModel.thread_id)
        .join(SalesLeadModel, SalesLeadModel.id == SalesThreadModel.lead_id)
        .where(MessageModel.campaign_id == built.campaign_id, MessageModel.step == 0)
        .order_by(MessageModel.id)
    )
    rows = (await session.execute(statement)).tuples().all()
    assert len(rows) == 5
    for index, (msg, lead) in enumerate(rows):
        lead.timezone = "Europe/Berlin" if index in (1, 2) else "UTC"
        lead.updated_at = sample.BEFORE
        msg.created_at = sample.BEFORE
        msg.updated_at = sample.OVERDUE
        if index >= 3:
            msg.status = MessageStatus.SENT
            msg.sent_at = sample.BEFORE
            msg.sender_id = box.id
            msg.internet_message_id = f"<prior-{index}@firstdays.example.test>"
            msg.next_action_at = replay.START + timedelta(days=index - 3, hours=12)
    await session.flush()
    return Scenario(
        tuple(msg.id for msg, _ in rows),
        tuple(lead.id for _, lead in rows),
        box.id,
        {lead.id: lead.email for _, lead in rows},
    )


def _hour(at: datetime) -> datetime:
    return at.astimezone(UTC).replace(minute=0, second=0, microsecond=0)


async def _forecast(session: AsyncSession, at: datetime, data: Scenario) -> list[Delivery]:
    decisions = await resume_reasons.reasons(session, now=at)
    day = await resume_day.plan(session, now=at, decisions=decisions)
    assert day.blocked is None
    firsts = [item for item in decisions if item.row.first]
    remaining = data.numbers[:3] if at == START else data.numbers[2:3]
    assert {item.row.message_id: item.reason for item in firsts} == dict.fromkeys(
        remaining, Reason.READY
    )
    previous = 3 if at == START else 4
    [due] = [item for item in decisions if item.row.message_id == data.numbers[previous]]
    assert due.reason is Reason.READY
    assert due.row.step == 1
    assert due.row.due_at == at.replace(hour=12, minute=0)
    assert (day.first, day.followups) == (len(remaining) - int(at == START), 1)
    return [
        (item.row.lead_id, item.row.step, item.sender_id, _hour(item.at))
        for item in day.letters
    ]


async def _actual(session: AsyncSession) -> list[Delivery]:
    statement = (
        select(SalesThreadModel.lead_id, MessageModel)
        .join(MessageModel, MessageModel.thread_id == SalesThreadModel.thread_id)
        .where(MessageModel.sent_at >= START, MessageModel.sent_at < END)
        .order_by(MessageModel.sent_at, MessageModel.id)
        .execution_options(populate_existing=True)
    )
    delivered = []
    for lead_id, msg in (await session.execute(statement)).tuples():
        assert msg.status is MessageStatus.SENT
        assert msg.sender_id is not None
        assert msg.sent_at is not None
        delivered.append((lead_id, msg.step, msg.sender_id, _hour(msg.sent_at)))
    return delivered


async def _check_cap(session: AsyncSession, data: Scenario, at: datetime) -> None:
    decisions = await resume_reasons.reasons(session, now=at)
    assert {d.row.lead_id: d.reason for d in decisions if d.row.first} == {
        data.leads[2]: Reason.CAP
    }
    facts = await autosend.facts(session, at)
    assert facts.waiting.ids == (data.numbers[2],)
    stop = facts.stop()
    assert stop is not None
    assert stop[0] is autosend.Stop.CAP


async def test_first_days_across_overlapping_windows(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = monotonic()
    data = await _prepare(session, monkeypatch)
    source = _transports()  # Штатный NullTransport тестов продаж.
    monkeypatch.setattr(socket, "getaddrinfo", replay._forbidden)
    monkeypatch.setattr(socket.socket, "connect", replay._forbidden)
    monkeypatch.setattr(socket.socket, "connect_ex", replay._forbidden)
    assert (await autosend_window.in_window(session, START)).ids == data.numbers[1:3]
    expected = await _forecast(session, START, data)
    assert expected == [
        (data.leads[1], 0, data.box, _hour(START)),
        (data.leads[0], 0, data.box, replay.START.replace(hour=10)),
        (data.leads[3], 1, data.box, replay.START.replace(hour=12)),
    ]
    firsts = []
    later = 0
    for at in _clock():
        if at == MIDNIGHT:
            second = await _forecast(session, at, data)
            assert second == [
                (data.leads[2], 0, data.box, MIDNIGHT.replace(hour=9)),
                (data.leads[4], 1, data.box, MIDNIGHT.replace(hour=12)),
            ]
            expected.extend(second)
        if at == START + timedelta(minutes=10):
            waiting = await autosend_window.in_window(session, at)
            assert waiting.ids == (data.numbers[0], data.numbers[2])
        result = await autosend.run(session, source, now=at)
        assert not result.refused, (at, result.details)
        assert result.unsure is None
        firsts.extend((number, at) for number in result.sent)
        report = await followups.send_due(session, transport=source, limit=5, now=at)
        assert (report.unknown, report.stopped) == (0, 0), (at, report)
        later += report.sent
        if at == replay.START.replace(hour=11):
            await _check_cap(session, data, at)
    assert firsts == [
        (data.numbers[1], START),
        (data.numbers[0], START + timedelta(minutes=10)),
        (data.numbers[2], MIDNIGHT.replace(hour=9)),
    ]
    assert later == 2
    assert await _actual(session) == expected
    assert Counter(item.to for item in _seen(source)) == Counter(data.addresses.values())
    assert monotonic() - started <= 120
