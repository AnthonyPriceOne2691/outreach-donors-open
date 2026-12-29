"""Площадка в оффере бизнесу ниши узнаётся в обеих записях имени IDN."""

from __future__ import annotations

import pytest
from backend.features.core.domain import MessageStatus
from backend.features.core.models.outreach import MessageModel
from backend.features.core.models.run import RunModel
from backend.features.crawl.niche import NICHE
from backend.features.letters.attempts import EXAMPLE_WITHDRAWN
from backend.features.letters.offer_standing import OfferRefused, _named, check_offer
from backend.features.letters.sending import Sending, StalePriceError
from sqlalchemy.ext.asyncio import AsyncSession
from tests.test_letters_advertisers import NOW, build_offers, offers, priced_donor, stage_two_sender
from tests.test_letters_idn_hosts import ACE, SHOWN
from tests.test_niche_letters import (
    BOOKIE,
    DONOR,
    _business,
    _donor,
    _queued_niche_offer,
    _stronger_site_in_the_run,
)
from tests.thread_letters import Recording


async def _queued(session: AsyncSession) -> MessageModel:
    """Единственный принятый донор прогона хранится в ASCII, в письме он назван по-русски."""
    await priced_donor(session, ACE)
    run_id = await _business(session)
    run = await session.get(RunModel, run_id)
    assert run is not None
    run.candidates = {**(run.candidates or {}), "hosts": [BOOKIE, ACE]}
    await session.flush()
    await build_offers(session, audience=NICHE, campaign_name="Ниша")
    await stage_two_sender(session)
    [letter] = await offers(session)
    assert letter.status is MessageStatus.QUEUED
    assert SHOWN in (letter.body or "")
    assert ACE not in (letter.body or "")
    return letter


@pytest.mark.parametrize("typed", [None, SHOWN.upper(), ACE.upper()])
async def test_fresh_example_allows_the_offer(
    session: AsyncSession, filled_legal: None, typed: str | None
) -> None:
    letter = await _queued(session)
    if typed is not None:
        letter.body = f"Пример площадки — ({typed})."
    await session.commit()
    transport = Recording()

    await Sending(session, transport, now=NOW).send(letter.id)

    assert [item.message_id for item in transport.seen] == [letter.id]
    await session.refresh(letter)
    assert letter.status is MessageStatus.SENT


async def _assert_withdrawn(session: AsyncSession, letter: MessageModel) -> None:
    refused = await check_offer(session, letter, host=BOOKIE, now=NOW)
    assert refused is not None
    assert refused.reason is OfferRefused.EXAMPLE
    await session.refresh(letter)
    assert (letter.status, letter.failure_reason) == (MessageStatus.STOPPED, EXAMPLE_WITHDRAWN)
    assert letter.next_action_at is None
    assert letter.thread_id is None


@pytest.mark.parametrize("typed", [None, SHOWN.upper(), ACE.upper()])
async def test_excluded_example_is_withdrawn_with_its_own_reason(
    session: AsyncSession, filled_legal: None, typed: str | None
) -> None:
    letter = await _queued(session)
    if typed is not None:
        letter.body = f"Площадка {typed}, о которой мы говорили."
    (await _donor(session, ACE)).dr = 90
    await session.commit()

    await _assert_withdrawn(session, letter)


async def test_excluded_handwritten_example_overrides_a_fresh_one(
    session: AsyncSession, filled_legal: None
) -> None:
    letter = await _queued_niche_offer(session)
    await _stronger_site_in_the_run(session, ACE)
    assert DONOR in (letter.body or "")
    letter.body = f"{letter.body}\nЕщё одна площадка — {SHOWN.upper()}."
    await session.commit()

    await _assert_withdrawn(session, letter)


@pytest.mark.parametrize("name", [SHOWN, ACE])
async def test_subdomain_does_not_confirm_the_example(
    session: AsyncSession, filled_legal: None, name: str
) -> None:
    letter = await _queued(session)
    letter.body = f"Пример площадки — blog.{name}."
    await session.commit()
    transport = Recording()

    with pytest.raises(StalePriceError):
        await Sending(session, transport, now=NOW).send(letter.id)

    assert transport.seen == []
    await session.refresh(letter)
    assert letter.status is MessageStatus.QUEUED


@pytest.mark.parametrize("host", [ACE, SHOWN, ACE.upper(), SHOWN.upper()])
@pytest.mark.parametrize("name", [SHOWN.upper(), ACE.upper()])
def test_whole_name_in_either_spelling(host: str, name: str) -> None:
    assert _named(host, f"Площадка «{name}».")
    assert _named(host, f"{name}.")
    assert not _named(host, f"другой{name}")
    assert not _named(host, f"shop-{name}")
    assert not _named(host, f"blog.{name}")
    assert not _named(host, f"{name}.example.test")
    assert not _named(host, f"{name}-shop")
    assert not _named(host, f"{name}другой")


def test_empty_name_does_not_match_punctuation() -> None:
    assert not _named("", "Пример площадки — ().")
