"""Оффер по ссылке проверяет целую страницу и решение о бизнесе перед отправкой."""

from __future__ import annotations

import pytest
from backend.features.core.domain import MessageStatus
from backend.features.core.models.advertisers import AdvertiserModel
from backend.features.core.models.domain import DomainModel
from backend.features.core.models.outreach import CampaignModel, MessageModel
from backend.features.crawl import niche
from backend.features.letters.attempts import LINK_WITHDRAWN
from backend.features.letters.sending import RemovedAdvertiserError, Sending, WithdrawnLinkError
from sqlalchemy.ext.asyncio import AsyncSession
from tests.test_advertiser_withdraw import BRAND, BY, _advertiser, _bought, _promoted
from tests.test_letters_advertisers import (
    DONOR,
    NOW,
    build_offers,
    offers,
    priced_donor,
    stage_two_sender,
)
from tests.thread_letters import Recording

PAGE = f"https://{DONOR}/blog"


async def _queued(session: AsyncSession, page: str) -> tuple[AdvertiserModel, MessageModel]:
    await priced_donor(session)
    candidate = await _bought(session)
    candidate.best_page_url = page
    await session.flush()
    await _promoted(session)
    await build_offers(session, audience=niche.LINKS)
    [letter] = await offers(session)
    advertiser = await _advertiser(session)
    assert advertiser is not None
    assert advertiser.best_page_url == page
    assert page in (letter.body or "")
    assert letter.status is MessageStatus.QUEUED
    await stage_two_sender(session)
    await session.commit()
    return advertiser, letter


@pytest.mark.parametrize(
    "old_page",
    [PAGE + "/post-1", PAGE + ".html", PAGE + "?page=2", PAGE + "#part", PAGE + ",more"],
)
async def test_changed_page_stops_the_offer_with_its_own_reason(
    session: AsyncSession, filled_legal: None, old_page: str
) -> None:
    advertiser, letter = await _queued(session, old_page)
    advertiser.best_page_url = PAGE
    await session.commit()
    transport = Recording()

    with pytest.raises(WithdrawnLinkError):
        await Sending(session, transport, now=NOW).send(letter.id)

    assert transport.seen == []
    await session.refresh(letter)
    assert (letter.status, letter.failure_reason) == (MessageStatus.STOPPED, LINK_WITHDRAWN)
    assert letter.thread_id is None
    assert letter.next_action_at is None


@pytest.mark.parametrize(
    "body",
    [
        f"See {PAGE}",
        f"See ({PAGE}).",
        f"See {PAGE}. More details follow.",
        f"See {PAGE}, where we found the link.",
        f"See https://{DONOR.upper()}/blog.",
    ],
)
async def test_current_page_is_accepted_in_prose(
    session: AsyncSession, filled_legal: None, body: str
) -> None:
    _, letter = await _queued(session, PAGE)
    letter.body = body
    await session.commit()
    transport = Recording()

    await Sending(session, transport, now=NOW).send(letter.id)

    assert [item.message_id for item in transport.seen] == [letter.id]
    await session.refresh(letter)
    assert letter.status is MessageStatus.SENT


@pytest.mark.parametrize(
    "body",
    [f"See https://{DONOR}/Blog", f"See https://other.example.test/?url={PAGE}"],
)
async def test_different_path_case_or_embedded_address_is_refused(
    session: AsyncSession, filled_legal: None, body: str
) -> None:
    _, letter = await _queued(session, PAGE)
    letter.body = body
    await session.commit()
    transport = Recording()

    with pytest.raises(WithdrawnLinkError):
        await Sending(session, transport, now=NOW).send(letter.id)

    assert transport.seen == []
    await session.refresh(letter)
    assert (letter.status, letter.failure_reason) == (MessageStatus.STOPPED, LINK_WITHDRAWN)


async def test_page_without_scheme_is_refused(session: AsyncSession, filled_legal: None) -> None:
    advertiser, letter = await _queued(session, PAGE)
    address = f"{DONOR}/blog"
    advertiser.best_page_url = address
    letter.body = f"See {address}."
    await session.commit()
    transport = Recording()

    with pytest.raises(WithdrawnLinkError):
        await Sending(session, transport, now=NOW).send(letter.id)

    assert transport.seen == []
    await session.refresh(letter)
    assert (letter.status, letter.failure_reason) == (MessageStatus.STOPPED, LINK_WITHDRAWN)
    assert letter.next_action_at is None


async def test_declined_niche_business_cannot_receive_a_link_campaign(
    session: AsyncSession, filled_legal: None
) -> None:
    domain = DomainModel(host=BRAND)
    session.add(domain)
    await session.flush()
    business = AdvertiserModel(domain_id=domain.id, source=niche.NICHE)
    session.add(business)
    await session.flush()
    await niche.decide(session, business.id, write=True, by=BY, now=NOW)
    advertiser, letter = await _queued(session, PAGE)
    assert advertiser.source == niche.NICHE
    assert advertiser.confirmed_by_human is True
    campaign = await session.get(CampaignModel, letter.campaign_id)
    assert campaign is not None
    assert campaign.audience == niche.LINKS

    decided = await niche.decide(session, advertiser.id, write=False, by=BY, now=NOW)
    await session.commit()
    assert decided.stopped == 0
    await session.refresh(letter)
    assert letter.status is MessageStatus.QUEUED
    transport = Recording()

    with pytest.raises(RemovedAdvertiserError, match="не пишем") as refused:
        await Sending(session, transport, now=NOW).send(letter.id)

    assert transport.seen == []
    await session.refresh(letter)
    assert (letter.status, letter.failure_reason) == (MessageStatus.STOPPED, str(refused.value))
    assert letter.next_action_at is None
