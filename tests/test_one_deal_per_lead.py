"""Строка 52. Одна передача лида на независимых соединениях стенда Д03."""

from __future__ import annotations

import asyncio

from backend.api.replies import routes
from backend.api.threads import routes as threads
from backend.features.core.domain import ReplyKind, Stage
from backend.features.core.models.access import UserModel
from backend.features.core.models.lead_kommo import LeadKommoModel
from backend.features.core.models.outreach import CampaignModel, ReplyModel, ThreadModel
from backend.features.lead_kommo import handoff, jobs
from backend.features.replies import lead_auto
from backend.features.replies.advertiser_reply import Kind, Read
from backend.features.replies.lead_decision import MODEL_BY
from backend.features.replies.repository import LeadError, ReplyRepository
from sqlalchemy import select
from tests import test_d03_rollback as rollback
from tests.test_lead_auto_price import NOW, PRICE

stand = rollback.case
FIRST = "first@operators.example"
SECOND = "second@operators.example"


async def _take(
    stand: rollback._Case, reply_id: int, author: str, ready: asyncio.Barrier | None = None
) -> str:
    async with stand.factory() as session:
        if ready is not None:
            await ReplyRepository(session).reply(reply_id)
            await ready.wait()
        try:
            result = await routes.take_lead(reply_id, UserModel(email=author), session)
        except LeadError as exc:
            await session.rollback()
            return str(exc)
        assert result.reviewed_by == author
        assert result.handoff == "off"
        return author


async def _one_deal(stand: rollback._Case, author: str) -> None:
    assert stand.queued
    async with stand.factory() as session:
        row = (await session.scalars(select(LeadKommoModel))).one()
        assert row.reply_id == stand.reply_id
        assert row.started_by == author
        assert set(stand.queued) == {row.id}
        row_id = row.id
        thread_id = row.thread_id
    for queued in stand.queued:
        result = await jobs.run(queued)
        assert result["state"] == handoff.State.DONE.value
        assert result["kommo_lead_id"] == rollback.CREATED.id
    assert (await jobs.run(row_id))["kommo_lead_id"] == rollback.CREATED.id
    stand.gateway.create_complex_lead.assert_awaited_once()
    stand.alert.assert_not_awaited()
    async with stand.factory() as fresh:
        saved = (await fresh.scalars(select(LeadKommoModel))).one()
        assert saved.id == row_id
        assert saved.attempts == 1
        assert saved.kommo_lead_id == rollback.CREATED.id
        assert saved.started_by == author
        view = await threads.one_thread(thread_id, UserModel(email=FIRST), fresh)
        assert view.lead_kommo is not None
        assert view.lead_kommo.id == row_id
        assert view.lead_kommo.by == author
        assert view.lead_kommo.kommo_lead_id == rollback.CREATED.id


async def _another_reply(stand: rollback._Case, *, new_thread: bool) -> int:
    async with stand.factory() as session:
        original = await ReplyRepository(session).reply(stand.reply_id)
        assert original.thread_id is not None
        assert original.from_email
        thread = await session.get(ThreadModel, original.thread_id)
        assert thread is not None
        address = "other@advertiser.example"
        if new_thread:
            campaign = CampaignModel(stage=Stage.ADVERTISERS, name="second offer")
            session.add(campaign)
            await session.flush()
            thread = ThreadModel(
                domain_id=thread.domain_id,
                campaign_id=campaign.id,
                contact_id=thread.contact_id,
            )
            session.add(thread)
            await session.flush()
            assert thread.id != original.thread_id
            address = original.from_email.upper()
        else:
            assert address != original.from_email
        reply = ReplyModel(
            thread_id=thread.id,
            kind=ReplyKind.HUMAN,
            from_email=address,
            raw_body=PRICE,
        )
        session.add(reply)
        await session.flush()
        reply_id = reply.id
        await session.commit()
        return reply_id


async def test_two_operators_see_the_winner(stand: rollback._Case) -> None:
    """Оба оператора прочли ответ до решения. Проигравший видит автора решения."""
    ready = asyncio.Barrier(2)
    async with asyncio.timeout(15), asyncio.TaskGroup() as tasks:
        first = tasks.create_task(_take(stand, stand.reply_id, FIRST, ready))
        second = tasks.create_task(_take(stand, stand.reply_id, SECOND, ready))
    results = [first.result(), second.result()]
    [winner] = [result for result in results if result in {FIRST, SECOND}]
    [refusal] = [result for result in results if result != winner]
    assert "уже в работе" in refusal
    assert winner in refusal
    assert len(stand.queued) == 1
    async with stand.factory() as fresh:
        reply = await ReplyRepository(fresh).reply(stand.reply_id)
        assert reply.reviewed_by == winner
    await _one_deal(stand, winner)


async def test_auto_and_manual_take_share_the_pending_deal(stand: rollback._Case) -> None:
    """Оператор забирает лид модели до исполнения задачи. Все задачи создают одну сделку."""
    read = Read(kind=Kind.PRICE_QUESTION, quote=PRICE, confidence=1.0)
    async with stand.factory() as auto:
        reply = await ReplyRepository(auto).reply(stand.reply_id)
        assert lead_auto.gate(read) is None
        handed, reason = await lead_auto.hand(auto, reply, read, now=NOW)
        assert handed is not None
        assert reason is None
        await auto.commit()
        await lead_auto.queue_after(handed)
    assert stand.queued == [handed.row_id]
    assert await _take(stand, stand.reply_id, FIRST) == FIRST
    async with stand.factory() as fresh:
        saved = await ReplyRepository(fresh).reply(stand.reply_id)
        assert saved.reviewed_by == FIRST
    await _one_deal(stand, MODEL_BY)


async def test_changed_mailbox_keeps_first_deal(stand: rollback._Case) -> None:
    """Другой адрес в прежнем диалоге не меняет исходный ответ сделки."""
    assert await _take(stand, stand.reply_id, FIRST) == FIRST
    assert len(stand.queued) == 1
    await jobs.run(stand.queued[0])
    second = await _another_reply(stand, new_thread=False)
    assert await _take(stand, second, SECOND) == SECOND
    assert len(stand.queued) == 1
    await _one_deal(stand, FIRST)


async def test_same_person_in_new_thread_keeps_first_deal(stand: rollback._Case) -> None:
    """Прежний ключ только по переписке создавал вторую строку для того же адреса."""
    assert await _take(stand, stand.reply_id, FIRST) == FIRST
    assert len(stand.queued) == 1
    await jobs.run(stand.queued[0])
    second = await _another_reply(stand, new_thread=True)
    assert await _take(stand, second, SECOND) == SECOND
    assert len(stand.queued) == 1
    await _one_deal(stand, FIRST)
