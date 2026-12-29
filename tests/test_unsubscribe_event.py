"""Отписка через почтовую платформу действует на адрес во всех его сайтах."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from backend.features.core.domain import ContactSource, MessageStatus, Stage, SuppressionReason
from backend.features.core.models.donor import ContactModel
from backend.features.core.models.ops import SuppressionModel
from backend.features.core.models.outreach import CampaignModel, MessageModel
from backend.features.letters.events import DeliveryEvent, apply_events
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from tests.conftest import make_donor

NOW = datetime(2026, 12, 29, 12, tzinfo=UTC)
EMAIL = "editor@shared.example.test"
OTHER = "other@first.example.test"


async def _queued(session: AsyncSession, host: str, stage: Stage) -> MessageModel:
    domain = await make_donor(session, host, email=EMAIL)
    campaign = CampaignModel(stage=stage, name=host, status="running")
    session.add(campaign)
    await session.flush()
    contact_id = await session.scalar(
        select(ContactModel.id).where(
            ContactModel.domain_id == domain.id,
            ContactModel.email == EMAIL,
        )
    )
    assert contact_id is not None
    letter = MessageModel(
        campaign_id=campaign.id,
        domain_id=domain.id,
        contact_id=contact_id,
        step=0,
        status=MessageStatus.QUEUED,
        subject="Hello",
        body="Hello",
        idempotency_key=f"{stage.value}:{host}:queued",
    )
    session.add(letter)
    await session.flush()
    return letter


async def _sent(session: AsyncSession, queued: MessageModel) -> MessageModel:
    letter = MessageModel(
        campaign_id=queued.campaign_id,
        domain_id=queued.domain_id,
        contact_id=queued.contact_id,
        step=0,
        status=MessageStatus.SENT,
        subject="Hello",
        body="Hello",
        sent_at=NOW - timedelta(days=1),
        next_action_at=NOW + timedelta(days=3),
        idempotency_key="donors:first.example.test:sent",
    )
    session.add(letter)
    await session.flush()
    return letter


@pytest.mark.parametrize("kind", ["unsubscribe", "group_unsubscribe"])
async def test_unsubscribe_stops_one_address_on_two_sites(
    session: AsyncSession,
    kind: str,
) -> None:
    first = await _queued(session, "first.example.test", Stage.DONORS)
    second = await _queued(session, "second.example.test", Stage.ADVERTISERS)
    sent = await _sent(session, first)
    contact = ContactModel(domain_id=first.domain_id, email=OTHER, source=ContactSource.PAGE)
    session.add(contact)
    await session.flush()
    other = MessageModel(
        campaign_id=first.campaign_id,
        domain_id=first.domain_id,
        contact_id=contact.id,
        step=0,
        status=MessageStatus.QUEUED,
        subject="Hello",
        body="Hello",
        idempotency_key="donors:first.example.test:other",
    )
    session.add(other)
    await session.flush()
    event = DeliveryEvent(kind, sent.id, f"  {EMAIL.upper()}  ")

    report = await apply_events(session, [event], now=NOW)
    await session.flush()
    assert (report.unknown, report.complained, report.bounced) == (0, 0, 0)
    for letter in (first, second, sent, other):
        await session.refresh(letter)
    assert first.status is MessageStatus.STOPPED
    assert second.status is MessageStatus.STOPPED
    assert other.status is MessageStatus.QUEUED
    assert sent.status is MessageStatus.SENT
    assert sent.next_action_at is None
    row = (await session.scalars(select(SuppressionModel))).one()
    assert row.email == EMAIL
    assert row.domain_id is None
    assert row.stage is None
    assert row.expires_at is None
    assert row.reason is SuppressionReason.UNSUBSCRIBED
    original_id = row.id

    await apply_events(session, [event], now=NOW)
    await session.flush()
    assert (await session.scalars(select(SuppressionModel.id))).all() == [original_id]
    await apply_events(session, [DeliveryEvent("group_resubscribe", sent.id, EMAIL)], now=NOW)
    await session.flush()
    assert (await session.scalars(select(SuppressionModel.id))).all() == [original_id]


async def test_unsubscribe_without_our_letter_changes_nothing(session: AsyncSession) -> None:
    queued = await _queued(session, "first.example.test", Stage.DONORS)
    sent = await _sent(session, queued)
    due = sent.next_action_at
    events = [
        DeliveryEvent("unsubscribe", None, EMAIL),
        DeliveryEvent("unsubscribe", sent.id + 10000, EMAIL),
        DeliveryEvent("unsubscribe", sent.id, OTHER),
    ]

    report = await apply_events(session, events, now=NOW)
    await session.flush()
    await session.refresh(queued)
    await session.refresh(sent)
    assert report.unknown == len(events)
    assert queued.status is MessageStatus.QUEUED
    assert sent.status is MessageStatus.SENT
    assert sent.next_action_at == due
    assert (await session.scalars(select(SuppressionModel))).all() == []


async def test_empty_event_address_does_not_create_a_ban(session: AsyncSession) -> None:
    queued = await _queued(session, "first.example.test", Stage.DONORS)
    sent = await _sent(session, queued)
    sent.contact_id = None
    await session.flush()
    due = sent.next_action_at

    await apply_events(session, [DeliveryEvent("unsubscribe", sent.id, "  ")], now=NOW)
    await session.flush()
    await session.refresh(sent)
    await session.refresh(queued)
    assert sent.next_action_at == due
    assert queued.status is MessageStatus.QUEUED
    assert (await session.scalars(select(SuppressionModel))).all() == []
