"""№12. Один лид на переписку при повторе входящего события и задачи сделки."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock

import pytest
from backend.config import outreach, reply_kind
from backend.features.core.domain import MessageStatus, ReplyKind, Stage
from backend.features.core.models.domain import DomainModel
from backend.features.core.models.lead_kommo import LeadKommoModel
from backend.features.core.models.outreach import (
    CampaignModel,
    MessageModel,
    ReplyModel,
    ThreadModel,
)
from backend.features.lead_kommo import handoff, jobs
from backend.features.replies import lead_auto, reply_kind_pass
from backend.features.replies.advertiser_reply import Kind, Read, ReplyKindClient, judged
from backend.features.replies.inbound import Incoming
from backend.features.replies.lead_decision import MODEL_BY
from backend.features.replies.pipeline import Inbox
from backend.features.sales.kommo_types import CreatedLead, NewLead
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

NOW = datetime(2026, 12, 27, 12, tzinfo=UTC)
PRICE = "What is your price for a guest post?"
OFFER = "Что именно вы предлагаете?"
CARD = "Our rate is $120 per guest post."
MIXED = "Guest post: 120 USD\nWhat exactly are you\noffering?"


@pytest.fixture
def queued(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    monkeypatch.setattr(reply_kind, "LEAD_KOMMO_AUTO", True)
    monkeypatch.setattr(outreach, "LEAD_KOMMO_TAG", "priceproof")
    queue = AsyncMock(return_value=True)
    monkeypatch.setattr(jobs, "queue_soon", queue)
    return queue


async def _event(session: AsyncSession, text: str) -> Incoming:
    domain = DomainModel(host="advertiser.test")
    campaign = CampaignModel(stage=Stage.ADVERTISERS, name="priceproof")
    session.add_all([domain, campaign])
    await session.flush()
    thread = ThreadModel(domain_id=domain.id, campaign_id=campaign.id)
    session.add(thread)
    await session.flush()
    original = "<placement@outreach.test>"
    session.add(
        MessageModel(
            domain_id=domain.id,
            campaign_id=campaign.id,
            thread_id=thread.id,
            status=MessageStatus.SENT,
            sent_at=NOW,
            subject="Placement",
            body="We offer a sponsored placement.",
            internet_message_id=original,
            idempotency_key="priceproof-first",
        )
    )
    await session.flush()
    return Incoming(
        message_id="<answer@advertiser.test>",
        in_reply_to=original,
        to=("team@outreach.test",),
        from_email="editor@advertiser.test",
        subject="Re: Placement",
        text=text,
    )


def _reader(kind: Kind, quote: str, confidence: float = 0.99) -> Mock:
    form = json.dumps({"kind": kind.value, "quote": quote, "confidence": confidence})

    async def read(text: str, **_kwargs: object) -> Read:
        return judged(form, text, model="fixture")

    client = Mock(spec=ReplyKindClient)
    client.read = AsyncMock(side_effect=read)
    return client


async def _process_twice(session: AsyncSession, row_id: int, event: Incoming) -> None:
    created = CreatedLead(id=701, url="", contact_id=None, company_id=None, contact_found=False)
    gateway = Mock()
    gateway.create_complex_lead = AsyncMock(return_value=created)
    alert = AsyncMock(return_value=True)
    connection = await session.connection()
    for _ in range(2):
        async with AsyncSession(
            bind=connection, expire_on_commit=False, join_transaction_mode="create_savepoint"
        ) as worker:
            result = await handoff.process(worker, row_id, gateway, alert, now=NOW)
            assert result["state"] == handoff.State.DONE.value
            assert result["kommo_lead_id"] == created.id
    gateway.create_complex_lead.assert_awaited_once()
    lead = gateway.create_complex_lead.await_args.args[0]
    assert isinstance(lead, NewLead)
    assert lead.email == event.from_email
    assert lead.site == "advertiser.test"
    assert " ".join(event.text.split()) in " ".join(lead.note.split())
    alert.assert_not_awaited()


@pytest.mark.parametrize(
    ("kind", "text", "quote"),
    [
        pytest.param(Kind.PRICE_QUESTION, PRICE, PRICE, id="price-question"),
        pytest.param(Kind.PRICE_QUESTION, OFFER, OFFER, id="offer-question"),
        pytest.param(Kind.THEIR_PRICE, CARD, CARD, id="price-list"),
        pytest.param(Kind.THEIR_PRICE, MIXED, "Guest post: 120 USD", id="mixed-request"),
        pytest.param(
            Kind.THEIR_PRICE,
            "Our rate is $120, what is your price for a guest post?",
            "Our rate is $120",
            id="mixed-request-comma",
        ),
        pytest.param(
            Kind.THEIR_PRICE,
            "Наш тариф 120,50 USD, сколько стоит размещение?",
            "Наш тариф 120,50 USD",
            id="mixed-request-decimal-comma",
        ),
    ],
)
async def test_one_lead_after_event_and_job_replay(
    session: AsyncSession, queued: AsyncMock, kind: Kind, text: str, quote: str
) -> None:
    event = await _event(session, text)
    inbox = Inbox(session, now=NOW)
    first = await inbox.accept(event)
    assert first.bound
    assert first.kind is ReplyKind.HUMAN
    assert first.reply_id is not None
    await session.commit()
    client = _reader(kind, quote)
    passed = await reply_kind_pass.run(session, client, now=NOW, limit=10)
    assert passed.handed == 1
    assert passed.parked == 0
    reply = await session.get(ReplyModel, first.reply_id, populate_existing=True)
    assert reply is not None
    assert reply.thread_id is not None
    assert reply.reviewed_by == MODEL_BY
    assert reply.model_parse is not None
    assert reply.model_parse["handed"] is True
    assert reply.model_parse["letter"] is None
    assert reply.model_parse["letter_held"] is None
    thread_id = reply.thread_id
    rows = select(LeadKommoModel).where(LeadKommoModel.thread_id == thread_id)
    pending = (await session.scalars(rows)).one()
    assert pending.reply_id == first.reply_id
    assert pending.state == handoff.State.PENDING.value
    row_id = pending.id
    queued.assert_awaited_once_with(row_id)

    duplicate = await inbox.accept(event)
    assert duplicate.duplicate
    assert duplicate.reply_id is None
    await session.commit()
    again = await reply_kind_pass.run(session, client, now=NOW, limit=10)
    assert again.read == 0
    assert again.handed == 0
    client.read.assert_awaited_once()
    queued.assert_awaited_once_with(row_id)
    await _process_twice(session, row_id, event)
    stored = (await session.scalars(rows.execution_options(populate_existing=True))).one()
    assert stored.id == row_id
    assert stored.state == handoff.State.DONE.value
    assert stored.attempts == 1
    assert stored.kommo_lead_id == 701
    replies = select(ReplyModel.id).where(ReplyModel.inbound_message_id == event.message_id)
    assert (await session.scalars(replies)).one() == first.reply_id


@pytest.mark.parametrize(
    ("kind", "text", "quote"),
    [
        pytest.param(Kind.PRICE_QUESTION, "Thanks", PRICE, id="absent-quote"),
        pytest.param(Kind.PRICE_QUESTION, "", PRICE, id="quoted-mail-only"),
        pytest.param(Kind.PRICE_QUESTION, "What is your name?", "your name", id="off-topic"),
        pytest.param(Kind.THEIR_PRICE, "Our budget is $120.", "$120", id="budget"),
        pytest.param(
            Kind.THEIR_PRICE,
            "Our rate is $120, what is your name?",
            "Our rate is $120",
            id="rate-with-unrelated-question",
        ),
        pytest.param(Kind.THEIR_PRICE, "Our rates are attached.", "Our rates", id="no-rate"),
        pytest.param(Kind.THEIR_PRICE, f"No thanks. {CARD}", CARD, id="refusal"),
        pytest.param(Kind.PRICE_QUESTION, f"Unsubscribe. {PRICE}", PRICE, id="opt-out"),
        pytest.param(Kind.OTHER, PRICE, PRICE, id="different-kind"),
    ],
)
def test_price_requires_author_evidence(kind: Kind, text: str, quote: str) -> None:
    read = Read(kind=kind, quote=quote, confidence=0.99)
    assert not lead_auto.leads(read, text=text)


@pytest.mark.parametrize(
    ("enabled", "tag", "confidence"),
    [
        pytest.param(False, "priceproof", 0.99, id="switch-off"),
        pytest.param(True, "", 0.99, id="missing-tag"),
        pytest.param(True, "priceproof", 0.89, id="low-confidence"),
    ],
)
async def test_price_respects_gate(
    session: AsyncSession,
    queued: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
    enabled: bool,
    tag: str,
    confidence: float,
) -> None:
    monkeypatch.setattr(reply_kind, "LEAD_KOMMO_AUTO", enabled)
    monkeypatch.setattr(outreach, "LEAD_KOMMO_TAG", tag)
    event = await _event(session, PRICE)
    accepted = await Inbox(session, now=NOW).accept(event)
    assert accepted.bound
    await session.commit()
    client = _reader(Kind.PRICE_QUESTION, PRICE, confidence)
    passed = await reply_kind_pass.run(session, client, now=NOW, limit=10)
    assert passed.read == 1
    assert passed.handed == 0
    queued.assert_not_awaited()
    assert await session.scalar(select(LeadKommoModel.id)) is None
