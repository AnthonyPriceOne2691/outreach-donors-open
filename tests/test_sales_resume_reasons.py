"""Причины ожидания продаж на синтетической очереди без отправки."""

from __future__ import annotations

import pytest
from backend.config import outreach as cfg
from backend.features.core.domain import MessageStatus, Stage
from backend.features.core.models.outreach import CampaignModel, MessageModel
from backend.features.sales import chain, chain_text, letter, resume_reasons, sender
from backend.features.sales.agent import reading
from backend.features.sales.models import (
    LeadStatus,
    SalesLeadModel,
    SalesStoplistModel,
    SalesThreadModel,
)
from backend.features.sales.resume_reasons import Reason
from sqlalchemy.ext.asyncio import AsyncSession
from tests import test_sales_resume_rows as sample
from tests import test_sales_send_world as w


@pytest.fixture
async def world(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> w.World:
    return await w.world(session, monkeypatch)


async def _make(
    session: AsyncSession, world: w.World, number: int, *, followup: bool = False
) -> tuple[MessageModel, SalesLeadModel]:
    campaign = CampaignModel(stage=Stage.SALES, name=f"Reason {number}")
    session.add(campaign)
    await session.flush()
    thread, lead = await sample._thread(session, campaign, world.hypothesis_id, number)
    status = MessageStatus.SENT if followup else MessageStatus.QUEUED
    msg = sample._message(thread, "sample", status, 0, sample.OVERDUE if followup else None)
    msg.body = letter.signed("Example offer", (await sender.read(session)).in_language("en"))
    msg.subject = "Test offer"
    msg.sender_id = world.sales_box.id if followup else None
    session.add(msg)
    await session.flush()
    return msg, lead


async def _check(session: AsyncSession, expected: dict[int, Reason]) -> None:
    await session.flush()
    before = await sample._snapshot(session)
    found = await resume_reasons.reasons(session, now=sample.NOW)
    assert len(found) == len(expected)
    assert {item.row.message_id: item.reason for item in found} == expected
    assert all(item.next_step.strip() for item in found)
    for item in found:
        if item.reason is Reason.REBUILD:
            assert item.next_step == "Проверить данные лида и шаблон, пересобрать письмо."
        if item.reason is Reason.UNKNOWN:
            assert item.next_step == "Вручную сверить недостающие данные перед возобновлением."
    assert await sample._snapshot(session) == before


async def test_recipient_priority(session: AsyncSession, world: w.World) -> None:
    closed, lead = await _make(session, world, 1)
    lead.status = LeadStatus.REJECTED
    lead.verification_status = "hunter:unknown"
    listed, lead = await _make(session, world, 2)
    session.add(SalesStoplistModel(email=lead.email))
    checked, lead = await _make(session, world, 3)
    lead.verification_status = "hunter:unknown"
    checked.body = "Old signature"
    bounced, lead = await _make(session, world, 4)
    session.add(
        MessageModel(
            campaign_id=bounced.campaign_id,
            domain_id=lead.domain_id,
            thread_id=bounced.thread_id,
            status=MessageStatus.BOUNCED,
            sent_at=sample.BEFORE,
            failure_reason="550 5.1.1 user unknown",
            idempotency_key="resume-history",
        )
    )
    await _check(
        session,
        {
            closed.id: Reason.CLOSED,
            listed.id: Reason.CLOSED,
            checked.id: Reason.CHECK,
            bounced.id: Reason.BOUNCED,
        },
    )


async def test_signature_zone_and_missing_data(session: AsyncSession, world: w.World) -> None:
    stale, lead = await _make(session, world, 5)
    stale.body = "Example offer\n\nPrevious signature"
    lead.timezone = None
    zoneless, lead = await _make(session, world, 6)
    lead.timezone = None
    missing, _ = await _make(session, world, 7)
    missing.body = None
    unlinked, _ = await _make(session, world, 8)
    unlinked.thread_id = None
    world.sales_box.enabled = False
    await _check(
        session,
        {
            stale.id: Reason.SIGNATURE,
            zoneless.id: Reason.ZONE,
            missing.id: Reason.UNKNOWN,
            unlinked.id: Reason.UNKNOWN,
        },
    )


async def test_actual_price_and_version(session: AsyncSession, world: w.World) -> None:
    msg, _ = await _make(session, world, 9)
    signer = (await sender.read(session)).in_language("en")
    msg.body = letter.signed("Example offer $25", signer)
    await _check(session, {msg.id: Reason.UNKNOWN})
    for price, expected in ((25, Reason.READY), (35, Reason.PRICE)):
        template = chain_text.step_template(
            step=1,
            language="en",
            subject=w.SUBJECT,
            body=f"{w.FIRST_BODY} Price ${price}.",
        )
        await chain.save(session, template, hypothesis_id=None, author="тест", author_id=None)
        await _check(session, {msg.id: expected})


async def test_uncertain_template_price(
    session: AsyncSession, world: w.World, monkeypatch: pytest.MonkeyPatch
) -> None:
    msg, _ = await _make(session, world, 14)
    await _check(session, {msg.id: Reason.READY})
    offer = "€500"
    assert reading.prices_in(offer) == {(500, "EUR")}
    monkeypatch.setattr(reading.money, "normalize_currency", lambda marker: None)
    assert reading.amounts_in(offer) == {500}
    assert reading.prices_in(offer) == set()
    template = chain_text.step_template(
        step=1,
        language="en",
        subject=w.SUBJECT,
        body=f"{w.FIRST_BODY} {offer}",
    )
    await chain.save(session, template, hypothesis_id=None, author="тест", author_id=None)
    await _check(session, {msg.id: Reason.UNKNOWN})


async def test_lead_edited_after_build(session: AsyncSession, world: w.World) -> None:
    msg, lead = await _make(session, world, 15)
    msg.updated_at = sample.BEFORE
    lead.updated_at = sample.BEFORE
    await _check(session, {msg.id: Reason.READY})
    lead.company = "Updated Example Co"
    lead.updated_at = sample.OVERDUE
    await _check(session, {msg.id: Reason.REBUILD})


async def test_followup_uses_saved_step(session: AsyncSession, world: w.World) -> None:
    msg, lead = await _make(session, world, 10, followup=True)
    lead.verification_status = "hunter:unknown"
    link = await session.get(SalesThreadModel, msg.thread_id)
    assert link is not None
    link.followups = {"version": "previous", "steps": {"2": {"body": "Reminder $25"}}}
    template = chain_text.step_template(
        step=2, language="en", body="[reminder] fixed\nReminder $35."
    )
    await chain.save(session, template, hypothesis_id=None, author="тест", author_id=None)
    await _check(session, {msg.id: Reason.PRICE})
    link.followups = {"version": "previous", "steps": {"2": {"body": "Reminder $35"}}}
    await _check(session, {msg.id: Reason.READY})


async def test_mailbox_and_caps(
    session: AsyncSession, world: w.World, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, _ = await _make(session, world, 11)
    follow, _ = await _make(session, world, 12, followup=True)
    missing, _ = await _make(session, world, 13, followup=True)
    missing.sender_id = None
    world.sales_box.enabled = False
    await _check(session, {first.id: Reason.BOX, follow.id: Reason.BOX, missing.id: Reason.BOX})
    other = await w.mailbox(session, "other@alternate.example.test")
    await _check(session, {first.id: Reason.READY, follow.id: Reason.BOX, missing.id: Reason.BOX})
    other.enabled = False
    world.sales_box.enabled = True
    world.sales_box.daily_cap = 1
    follow.sent_at = sample.NOW
    await _check(session, {first.id: Reason.CAP, follow.id: Reason.READY, missing.id: Reason.BOX})
    monkeypatch.setattr(cfg, "FOLLOWUP_PER_SENDER_PER_DAY", 0)
    await _check(session, {first.id: Reason.CAP, follow.id: Reason.CAP, missing.id: Reason.BOX})


async def test_unfilled_subject(session: AsyncSession, world: w.World) -> None:
    msg, _ = await _make(session, world, 16)
    await _check(session, {msg.id: Reason.READY})
    msg.subject = w.SUBJECT
    assert letter.subject_problem(msg.subject) is not None
    await _check(session, {msg.id: Reason.REBUILD})


async def test_incomplete_sender(session: AsyncSession, world: w.World) -> None:
    msg, _ = await _make(session, world, 17)
    await _check(session, {msg.id: Reason.READY})
    await w.settings(session, physical_address=None)
    assert (await sender.read(session)).in_language("en").missing
    await _check(session, {msg.id: Reason.UNKNOWN})


async def test_missing_followup_step(session: AsyncSession, world: w.World) -> None:
    msg, _ = await _make(session, world, 18, followup=True)
    await _check(session, {msg.id: Reason.READY})
    link = await session.get(SalesThreadModel, msg.thread_id)
    assert link is not None
    template = chain_text.step_template(
        step=1,
        language="en",
        subject=w.SUBJECT,
        body=w.FIRST_BODY,
    )
    await chain.save(
        session,
        template,
        hypothesis_id=world.hypothesis_id,
        author="тест",
        author_id=None,
    )
    link.chain_hypothesis_id = world.hypothesis_id
    current = await chain.of_set(session, world.hypothesis_id, "en")
    assert 1 in current.steps
    assert 2 not in current.steps
    await _check(session, {msg.id: Reason.UNKNOWN})


async def test_unusable_saved_and_template_followup(session: AsyncSession, world: w.World) -> None:
    msg, lead = await _make(session, world, 19, followup=True)
    link = await session.get(SalesThreadModel, msg.thread_id)
    assert link is not None
    link.followups = {"steps": {"2": {"body": "Reminder for {{name}}"}}}
    await _check(session, {msg.id: Reason.READY})
    lead.name = w.ADDRESS
    signer = (await sender.read(session)).in_language("en")
    current = await chain.of_set(session, None, "en")
    values = letter.values_of(lead, "resume.example.test")
    reference = letter.rendered(current.steps[2], values)
    assert w.ADDRESS in reference.body
    assert letter.problem(letter.signed(reference.body, signer), signer) is not None
    await _check(session, {msg.id: Reason.REBUILD})


async def test_unread_direction_limit(
    session: AsyncSession, world: w.World, monkeypatch: pytest.MonkeyPatch
) -> None:
    msg, _ = await _make(session, world, 20)
    await _check(session, {msg.id: Reason.READY})
    monkeypatch.setattr(cfg, "direction_limit", lambda stage: 0)
    monkeypatch.setattr(cfg, "direction_unread", lambda stage: None)
    await _check(session, {msg.id: Reason.CAP})
    monkeypatch.setattr(cfg, "direction_unread", lambda stage: "OUTREACH_SALES_DAILY_LIMIT")
    await _check(session, {msg.id: Reason.UNKNOWN})


async def test_empty(session: AsyncSession) -> None:
    assert await resume_reasons.reasons(session, now=sample.NOW) == []
