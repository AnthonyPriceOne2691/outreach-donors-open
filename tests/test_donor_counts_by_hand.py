"""Двенадцать доменов с известными судьбами. Сверка главной, списка и отбора писем."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from backend.config import filters as filters_cfg
from backend.features.contacts import forms
from backend.features.contacts.preference import DEAD
from backend.features.core.domain import (
    ContactStatus,
    DonorStatus,
    MessageStatus,
    ReplyKind,
    Stage,
)
from backend.features.core.models.donor import ContactModel, DonorModel
from backend.features.core.models.outreach import CampaignModel, MessageModel, ReplyModel
from backend.features.donors.browse import DonorBrowser
from backend.features.donors.price_freshness import PriceState
from backend.features.donors.table_filters import DonorFilters, Review
from backend.features.letters.funnel import Funnel
from backend.features.letters.recipients import Recipients
from backend.features.ops.overview import DonorCounts, LetterCounts, overview
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from tests.test_overview import _campaign, _donor, _letter, _thread

# Два домена без решения и один отклонённый оставляют девять принятых.
# Из семи с адресом один в очереди. Отказ доставки входит в шесть написанных.
# Ответили двое с ценой. Автоответ в это число не входит.
EXPECTED_DONORS = DonorCounts(
    total=12,
    unchecked=1,
    suitable=11,
    accepted=9,
    rejected=1,
    with_email=7,
    form_only=1,
    written=6,
    replied=2,
    priced=2,
    priced_fresh=1,
)

# Семь первых писем и одна добивка. Смена решения сохраняет историю отправок.
DONOR_LETTERS = LetterCounts(queued=1, sent=8, delivered=5, bounced=1)
EXPECTED_LETTERS = {Stage.DONORS: DONOR_LETTERS}

# Очередь занимает адресата. После отказа у сайта нет запасного адреса.
EXPECTED_FUNNEL = Funnel(
    suitable=11,
    accepted=9,
    writable=9,
    with_contact=7,
    not_suppressed=7,
    not_written=0,
    next_address=0,
    exhausted=1,
)


async def _mail(
    session: AsyncSession,
    campaign: CampaignModel,
    name: str,
    status: MessageStatus,
) -> MessageModel:
    host = f"{name}.example"
    domain = await _donor(
        session,
        host,
        email=f"editor@{host}",
        status=DonorStatus.SUITABLE,
        review="accepted",
        contact_status=ContactStatus.FOUND,
        dr=35,
    )
    query = select(ContactModel).where(ContactModel.domain_id == domain.id)
    contact = await session.scalar(query)
    assert contact is not None
    thread = await _thread(session, campaign, domain)
    thread.contact_id = contact.id
    first = await _letter(session, campaign, domain, status, thread=thread)
    first.contact_id = contact.id
    if status is MessageStatus.BOUNCED:
        contact.verification_status = DEAD
    if name == "followup":
        followup = await _letter(
            session,
            campaign,
            domain,
            MessageStatus.SENT,
            step=1,
            thread=thread,
        )
        followup.contact_id = contact.id
        first.sent_at = datetime.now(UTC) - timedelta(days=10)
    await session.flush()
    return first


async def _price_reply(
    session: AsyncSession,
    campaign: CampaignModel,
    name: str,
    at: datetime,
) -> None:
    message = await _mail(session, campaign, name, MessageStatus.DELIVERED)
    message.sent_at = at - timedelta(days=1)
    reply = ReplyModel(
        thread_id=message.thread_id,
        message_id=message.id,
        kind=ReplyKind.HUMAN,
        raw_body="Placement costs 250 EUR.",
        price_white=Decimal(250),
        currency="EUR",
        confidence=0.95,
        created_at=at,
    )
    session.add(reply)
    await session.flush()
    target = update(DonorModel).where(DonorModel.domain_id == message.domain_id)
    values = target.values(
        last_price=Decimal(250),
        last_price_currency="EUR",
        last_price_at=at,
        last_price_reply_id=reply.id,
    )
    await session.execute(values)


async def _twelve_domains(session: AsyncSession, now: datetime) -> int:
    """Вернуть номер домена, у которого после отправки сменят решение."""
    await _donor(session, "unchecked.example", status=DonorStatus.UNCHECKED)
    await _donor(session, "suitable.example", status=DonorStatus.SUITABLE)
    await _donor(
        session,
        "no-address.example",
        status=DonorStatus.SUITABLE,
        review="accepted",
        contact_status=ContactStatus.NOT_FOUND,
        dr=35,
    )
    form = await _donor(
        session,
        "form.example",
        status=DonorStatus.SUITABLE,
        review="accepted",
        contact_status=ContactStatus.FORM_ONLY,
        dr=35,
    )
    form.contact_form_url = "https://form.example/contact"
    campaign = await _campaign(session)
    await _mail(session, campaign, "queued", MessageStatus.QUEUED)
    await _mail(session, campaign, "sent", MessageStatus.SENT)
    await _mail(session, campaign, "followup", MessageStatus.DELIVERED)
    await _mail(session, campaign, "bounced", MessageStatus.BOUNCED)
    auto = await _mail(session, campaign, "auto", MessageStatus.DELIVERED)
    auto_reply = ReplyModel(
        thread_id=auto.thread_id,
        message_id=auto.id,
        kind=ReplyKind.AUTO_REPLY,
        raw_body="Out of office.",
    )
    session.add(auto_reply)
    await _price_reply(session, campaign, "fresh", now)
    old = now - timedelta(days=filters_cfg.PRICE_TTL_DAYS + 1)
    await _price_reply(session, campaign, "stale", old)
    changed = await _mail(session, campaign, "changed", MessageStatus.DELIVERED)
    return changed.domain_id


async def _check_list(session: AsyncSession, now: datetime) -> None:
    browser = DonorBrowser(session)
    all_sites = await browser.page(DonorFilters(review=Review.ANY), now=now)
    assert all_sites.total == len(all_sites.rows) == 12
    accepted = await browser.page(DonorFilters(), now=now)
    assert accepted.total == len(accepted.rows) == 9
    without_email = {row.host for row in accepted.rows if not row.contacts}
    assert without_email == {"no-address.example", "form.example"}
    addressed = await browser.page(DonorFilters(has_contact=True), now=now)
    assert addressed.total == 7
    expected_hosts = {
        "queued.example",
        "sent.example",
        "followup.example",
        "bounced.example",
        "auto.example",
        "fresh.example",
        "stale.example",
    }
    assert {row.host for row in addressed.rows} == expected_hosts
    rejected = await browser.page(DonorFilters(review=Review.REJECTED), now=now)
    assert [row.host for row in rejected.rows] == ["changed.example"]
    priced = await browser.page(DonorFilters(price=PriceState.PRICED), now=now)
    assert priced.total == 2
    flags = {row.host: row.price_stale for row in priced.rows}
    assert flags == {"fresh.example": False, "stale.example": True}
    fresh = await browser.page(DonorFilters(price=PriceState.FRESH), now=now)
    assert fresh.total == 1
    assert [row.host for row in fresh.rows] == ["fresh.example"]
    stale = await browser.page(DonorFilters(price=PriceState.STALE), now=now)
    assert stale.total == 1
    assert [row.host for row in stale.rows] == ["stale.example"]


async def test_donor_counts_by_hand(session: AsyncSession) -> None:
    now = datetime.now(UTC)
    changed = await _twelve_domains(session, now)
    stages = {Stage.DONORS}
    before = await overview(session, now=now, stages=stages)
    assert before.donors.accepted == 10
    assert before.donors.with_email == 8
    assert before.donors.written == 7
    assert before.letters == EXPECTED_LETTERS

    target = update(DonorModel).where(DonorModel.domain_id == changed)
    await session.execute(target.values(review="rejected"))
    await session.flush()

    view = await overview(session, now=now, stages=stages)
    assert view.donors == EXPECTED_DONORS
    assert view.letters == EXPECTED_LETTERS
    assert view.waiting.forms == 1
    queued_forms = await forms.queue(session)
    assert [row.host for row in queued_forms] == ["form.example"]
    await _check_list(session, now)

    recipients = Recipients(session)
    funnel = await recipients.donor_funnel()
    assert funnel == EXPECTED_FUNNEL
    assert await recipients.donor_candidates(limit=12) == []
