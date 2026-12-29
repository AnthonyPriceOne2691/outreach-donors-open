"""Очередь продаж после паузы. Сорок ожиданий с заранее известными итогами."""

from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime, timedelta

from backend.features.core.domain import MessageStatus, ReplyKind, Stage
from backend.features.core.models.domain import DomainModel
from backend.features.core.models.outreach import (
    CampaignModel,
    MessageModel,
    ReplyModel,
    ThreadModel,
)
from backend.features.letters import forecast
from backend.features.letters.chain import ANSWER_STEP, FIRST_STEP, MAX_STEPS
from backend.features.letters.repository import LetterRepository
from backend.features.sales import hypotheses, mailing, resume_reasons, resume_rows
from backend.features.sales.models import SalesLeadModel, SalesThreadModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from tests import test_sales_send_world as w

NOW = datetime(2027, 1, 12, 9, tzinfo=UTC)
BEFORE = datetime(2026, 12, 16, 23, tzinfo=UTC)
OVERDUE = datetime(2027, 1, 9, 23, tzinfo=UTC)
FUTURE = datetime(2027, 1, 14, 8, tzinfo=UTC)


async def _thread(
    session: AsyncSession, campaign: CampaignModel, hypothesis_id: int, number: int
) -> tuple[ThreadModel, SalesLeadModel]:
    lead = await w.lead(session, hypothesis_id, f"lead{number}@resume.example.test")
    thread = ThreadModel(domain_id=lead.domain_id, campaign_id=campaign.id)
    session.add(thread)
    await session.flush()
    session.add(
        SalesThreadModel(
            thread_id=thread.id,
            lead_id=lead.id,
            language="en",
            chain_version="chain-test",
        )
    )
    await session.flush()
    return thread, lead


def _message(
    thread: ThreadModel,
    key: str,
    status: MessageStatus,
    step: int,
    due: datetime | None = None,
) -> MessageModel:
    return MessageModel(
        campaign_id=thread.campaign_id,
        thread_id=thread.id,
        domain_id=thread.domain_id,
        idempotency_key=f"resume:{thread.id}:{key}",
        status=status,
        step=step,
        created_at=BEFORE,
        sent_at=BEFORE if status in (MessageStatus.SENT, MessageStatus.DELIVERED) else None,
        next_action_at=due,
    )


async def _snapshot(session: AsyncSession) -> list[tuple[object, ...]]:
    result: list[tuple[object, ...]] = []
    for model in (
        CampaignModel,
        ThreadModel,
        SalesLeadModel,
        SalesThreadModel,
        MessageModel,
        ReplyModel,
    ):
        table = model.__table__
        records = await session.execute(select(table).order_by(*table.primary_key.columns))
        result.extend((table.name, *row) for row in records)
    return result


async def _forty(
    session: AsyncSession, campaign: CampaignModel, first_id: int, second_id: int
) -> list[resume_rows.ResumeRow]:
    expected = []
    # Двадцать первых, двенадцать первых добивок, восемь вторых добивок.
    groups = (
        (20, first_id, MessageStatus.QUEUED, 0, None, 0, BEFORE, 27),
        (12, first_id, MessageStatus.SENT, 0, OVERDUE, 1, OVERDUE, 3),
        (8, second_id, MessageStatus.DELIVERED, 1, FUTURE, 2, FUTURE, 0),
    )
    for count, hypothesis_id, status, step, due, pending, since, days in groups:
        for _ in range(count):
            thread, lead = await _thread(session, campaign, hypothesis_id, len(expected))
            message = _message(thread, "anchor", status, step, due)
            session.add(message)
            await session.flush()
            expected.append(
                resume_rows.ResumeRow(message.id, lead.id, hypothesis_id, pending, since, days)
            )
            if pending == 1:
                session.add(_message(thread, "retry", MessageStatus.QUEUED, 1))
    await session.flush()
    return expected


async def _excluded(session: AsyncSession, campaign: CampaignModel, hypothesis_id: int) -> None:
    thread, _ = await _thread(session, campaign, hypothesis_id, 100)
    reply = ReplyModel(thread_id=thread.id, kind=ReplyKind.HUMAN, raw_body="Test reply")
    session.add(reply)
    await session.flush()
    answer = _message(thread, "answer", MessageStatus.QUEUED, ANSWER_STEP)
    answer.answers_reply_id = reply.id
    session.add_all(
        [
            answer,
            _message(thread, "stopped", MessageStatus.STOPPED, FIRST_STEP),
            _message(thread, "unknown", MessageStatus.SENDING, FIRST_STEP, OVERDUE),
            _message(thread, "bounced", MessageStatus.BOUNCED, FIRST_STEP, OVERDUE),
            _message(thread, "finished", MessageStatus.SENT, MAX_STEPS - 1, OVERDUE),
            _message(thread, "no-date", MessageStatus.DELIVERED, FIRST_STEP),
        ]
    )
    other = CampaignModel(stage=Stage.DONORS, name="Other stage")
    session.add(other)
    await session.flush()
    foreign = ThreadModel(domain_id=thread.domain_id, campaign_id=other.id)
    session.add(foreign)
    await session.flush()
    session.add(_message(foreign, "foreign-first", MessageStatus.QUEUED, FIRST_STEP))
    session.add(_message(foreign, "foreign-followup", MessageStatus.SENT, 0, OVERDUE))
    await session.flush()


async def test_forty_waiting_letters_without_writes(session: AsyncSession) -> None:
    first = await hypotheses.add(session, "Resume A", None)
    second = await hypotheses.add(session, "Resume B", None)
    campaign = CampaignModel(stage=Stage.SALES, name="Resume test")
    session.add(campaign)
    await session.flush()
    expected = await _forty(session, campaign, first.id, second.id)
    await _excluded(session, campaign, first.id)
    before = await _snapshot(session)

    found = await resume_rows.rows(session, now=NOW)
    assert len(found) == len({row.message_id for row in found}) == 40
    assert found == sorted(expected, key=lambda row: (row.due_at, row.message_id))
    assert Counter(row.step for row in found) == {0: 20, 1: 12, 2: 8}
    assert Counter(row.hypothesis_id for row in found) == {first.id: 32, second.id: 8}
    assert Counter(row.waiting_days for row in found) == {27: 20, 3: 12, 0: 8}
    assert await resume_rows.rows(session, now=NOW) == found
    assert await _snapshot(session) == before

    queued = await LetterRepository(session).queued_count(stage=Stage.SALES)
    board = await mailing.board(session, now=NOW)
    assert sum(row.first for row in found) == queued == board.total.queued == 20
    until = NOW + timedelta(days=7)
    due = await forecast._due(session, Stage.SALES, NOW.date(), until)
    assert sum(counts.total() for counts in due.values()) == 20
    assert due[NOW.date()].total() == 12
    assert due[FUTURE.date()].total() == 8
    assert sum(not row.first for row in found) == sum(counts.total() for counts in due.values())
    assert await _snapshot(session) == before


async def test_letter_facts_only_for_requested_ids(session: AsyncSession) -> None:
    """Разбор по номерам включает отправленное письмо и исключает незапрошенное."""
    hypothesis = await hypotheses.add(session, "Resume facts", None)
    campaign = CampaignModel(stage=Stage.SALES, name="Resume facts")
    session.add(campaign)
    await session.flush()
    thread, lead = await _thread(session, campaign, hypothesis.id, 101)
    other, _ = await _thread(session, campaign, hypothesis.id, 102)
    sent = _message(thread, "sent", MessageStatus.SENT, FIRST_STEP, OVERDUE)
    queued = _message(other, "queued", MessageStatus.QUEUED, FIRST_STEP)
    session.add_all([sent, queued])
    await session.flush()
    before = await _snapshot(session)

    facts = await resume_reasons._facts(session, [sent.id])
    assert set(facts) == {sent.id}
    item = facts[sent.id]
    assert item.message.id == sent.id
    assert item.lead.id == lead.id
    assert item.link.thread_id == thread.id
    assert item.link.lead_id == lead.id
    domain = await session.get(DomainModel, lead.domain_id)
    assert domain is not None
    assert item.host == domain.host
    assert await resume_reasons._facts(session, []) == {}
    assert await _snapshot(session) == before


async def test_empty_queue(session: AsyncSession) -> None:
    assert await resume_rows.rows(session, now=NOW) == []
