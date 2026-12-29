"""Последнее слово донора при запоздалом и одновременном разборе ответов."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from itertools import permutations
from typing import cast

import pytest
from backend.features.core.domain import PriceSource, ReplyKind, Stage
from backend.features.core.models.domain import DomainModel
from backend.features.core.models.donor import DonorModel
from backend.features.core.models.outreach import CampaignModel, MessageModel, ReplyModel
from backend.features.donors.price import PRICE_COLUMNS
from backend.features.replies.extract import ExtractClient, Extracted
from backend.features.replies.pipeline import Parsed, Parser
from backend.features.replies.repository import ReplyRepository
from sqlalchemy import func, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from tests.test_donor_price_details import DAY, DECLINES, FULL, Said, _answer, _donor, _thread
from tests.test_send_race import committed_sessions

OLD = Extracted(
    price_white=Decimal("200"),
    currency="EUR",
    payment_methods=("Bank",),
    placement_days=30,
    link_type="nofollow",
    placement="sells",
    confidence=0.95,
)
SELLS = Extracted(placement="sells", placement_quote="we sell", confidence=0.95)


async def _parse(session: AsyncSession, reply_id: int, found: Extracted) -> Parsed:
    parser = Parser(session, cast(ExtractClient, Said(found)))
    return await parser.parse(reply_id)


async def _seed(session: AsyncSession) -> tuple[int, list[int]]:
    thread = await _thread(session)
    replies = [
        ReplyModel(
            thread_id=thread.id,
            kind=ReplyKind.HUMAN,
            raw_body=body,
            created_at=DAY + timedelta(days=day),
        )
        for day, body in enumerate(("Price 200 EUR", "White 150 USD, grey 200 USD"), 1)
    ]
    session.add_all(replies)
    await session.flush()
    result = thread.domain_id, [reply.id for reply in replies]
    await session.commit()
    return result


async def _assert_newest(session: AsyncSession, domain_id: int, reply_id: int) -> None:
    donor = await _donor(session)
    domain = await session.get(DomainModel, domain_id, populate_existing=True)
    assert domain is not None
    assert domain.seller_answer == "sells"
    assert domain.seller_answer_reply_id == reply_id
    assert domain.seller_answer_at == DAY + timedelta(days=2)
    assert donor.last_price_at == domain.seller_answer_at
    assert donor.last_price == donor.last_price_white == Decimal("150")
    assert donor.last_price_grey == Decimal("200")
    assert donor.last_price_currency == "USD"
    assert donor.last_payment_methods == ["PayPal", "Wise"]
    assert donor.last_placement_days == 5
    assert donor.last_link_type == "dofollow"
    assert donor.last_price_reply_id == reply_id
    assert donor.last_price_source == PriceSource.REPLY.value
    assert donor.last_offers == []
    assert donor.last_price_note is None and donor.last_price_by is None


@pytest.mark.parametrize("first", [0, 1])
async def test_two_parsers_keep_the_newer_price_and_details(first: int) -> None:
    """Первый фиксирует запись только после подтверждения ожидания в PostgreSQL."""
    found = (OLD, FULL)
    second = 1 - first
    async with committed_sessions() as factory:
        async with factory() as one, factory() as two:
            domain_id, ids = await _seed(one)
            cached_domain = await two.get(DomainModel, domain_id)
            cached_donor = await _donor(two)
            assert cached_domain is not None and cached_domain.seller_answer is None
            assert cached_donor.last_price is None
            owner = await one.scalar(select(func.pg_backend_pid()))
            waiter = await two.scalar(select(func.pg_backend_pid()))
            assert owner != waiter
            initial = await _parse(one, ids[first], found[first])
            assert initial.stored_price
            await one.flush()
            async with asyncio.timeout(8), asyncio.TaskGroup() as group:
                pending = group.create_task(_parse(two, ids[second], found[second]))
                while owner not in (await one.scalar(select(func.pg_blocking_pids(waiter)))):
                    assert not pending.done(), "Второй разбор прошёл без ожидания строки"
                    await asyncio.sleep(0.01)
                await one.commit()
            assert pending.result().stored_price is (second == 1)
            assert cached_domain.seller_answer_reply_id == ids[1]
            assert cached_donor.last_price == Decimal("150")
            await two.commit()
            await _assert_newest(one, domain_id, ids[1])


@pytest.mark.parametrize("order", list(permutations((1, 2, 3))))
@pytest.mark.parametrize("withdrawal", ["declines", "free"])
async def test_sells_without_amount_cannot_revive_a_withdrawn_price(
    session: AsyncSession, order: tuple[int, ...], withdrawal: str
) -> None:
    thread = await _thread(session)
    answers = {1: OLD, 2: replace(DECLINES, placement=withdrawal), 3: SELLS}
    ids = {}
    for day in order:
        ids[day] = (await _answer(session, thread, day, answers[day])).id
    donor = await _donor(session)
    assert all(getattr(donor, name) is None for name in PRICE_COLUMNS)
    domain = await session.get(DomainModel, thread.domain_id, populate_existing=True)
    assert domain is not None
    assert domain.seller_answer == "sells"
    assert domain.seller_answer_at == DAY + timedelta(days=3)
    assert domain.seller_answer_reply_id == ids[3]


@pytest.mark.parametrize("order", [(1, 2), (2, 1)])
async def test_a_new_price_after_a_decline_wins(
    session: AsyncSession, order: tuple[int, int]
) -> None:
    thread = await _thread(session)
    ids = {}
    for day in order:
        ids[day] = (await _answer(session, thread, day, DECLINES if day == 1 else FULL)).id
    await _assert_newest(session, thread.domain_id, ids[2])


async def test_unconfirmed_decline_does_not_cancel_a_price(session: AsyncSession) -> None:
    thread = await _thread(session)
    await _answer(session, thread, 2, replace(DECLINES, confidence=0.1))
    await _answer(session, thread, 3, SELLS)
    old = await _answer(session, thread, 1, OLD)
    donor = await _donor(session)
    assert donor.last_price == Decimal("200")
    assert donor.last_price_reply_id == old.id


@pytest.mark.parametrize("stage", [Stage.DONORS, Stage.ADVERTISERS])
async def test_message_without_thread_only_counts_for_donors(
    session: AsyncSession, stage: Stage
) -> None:
    thread = await _thread(session)
    campaign = CampaignModel(stage=stage, name="Проверка привязки")
    session.add(campaign)
    await session.flush()
    message = MessageModel(
        campaign_id=campaign.id, domain_id=thread.domain_id, idempotency_key="last-word"
    )
    session.add(message)
    await session.flush()
    refusal = ReplyModel(
        message_id=message.id,
        kind=ReplyKind.HUMAN,
        raw_body="We do not sell",
        placement="declines",
        confidence=0.1,
        reviewed_at=DAY + timedelta(days=4),
        created_at=DAY + timedelta(days=2),
    )
    session.add(refusal)
    await session.flush()
    await _answer(session, thread, 3, SELLS)
    await _answer(session, thread, 1, OLD)
    donor = await _donor(session)
    assert donor.last_price == (None if stage is Stage.DONORS else Decimal("200"))


@pytest.mark.parametrize("lock_domain", [True, False])
async def test_wait_for_each_row_is_bounded(lock_domain: bool) -> None:
    async with committed_sessions() as factory:
        async with factory() as holder, factory() as writer:
            domain_id, _ = await _seed(holder)
            if lock_domain:
                row = select(DomainModel.id).where(DomainModel.id == domain_id)
            else:
                row = select(DonorModel.id).where(DonorModel.domain_id == domain_id)
            assert await holder.scalar(row.with_for_update()) is not None
            await writer.execute(select(func.set_config("lock_timeout", "0", True)))
            repo = ReplyRepository(writer)
            async with asyncio.timeout(6):
                with pytest.raises(DBAPIError) as error:
                    await repo.record_seller_answer(
                        domain_id=domain_id, answer="declines", reply_id=None, at=DAY
                    )
            assert getattr(error.value.orig, "sqlstate", None) == "55P03"
            await writer.rollback()
            await holder.rollback()


@pytest.mark.parametrize("timeout", ["100ms", "1s", "9s"])
async def test_lock_timeout_is_restored(session: AsyncSession, timeout: str) -> None:
    thread = await _thread(session)
    await session.execute(select(func.set_config("lock_timeout", timeout, True)))
    await _answer(session, thread, 1, OLD)
    assert await session.scalar(select(func.current_setting("lock_timeout"))) == timeout


async def test_missing_domain_has_no_card(session: AsyncSession) -> None:
    repo = ReplyRepository(session)
    assert not await repo.record_seller_answer(
        domain_id=-1, answer="declines", reply_id=None, at=DAY
    )
    assert not await repo.store_price(domain_id=-1, price=Decimal("200"), currency="EUR", offers=[])
