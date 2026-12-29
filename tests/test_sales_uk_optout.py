"""Английская отписка с телефоном закрывает адрес для продаж и доноров."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import AsyncMock

from backend.features.core.domain import (
    MessageStatus,
    ReplyKind,
    Stage,
    SuppressionReason,
    ThreadStatus,
)
from backend.features.core.models.agent import AgentDraftModel
from backend.features.core.models.ops import SuppressionModel
from backend.features.core.models.outreach import ThreadModel
from backend.features.replies import outcome
from backend.features.sales import reply_handoff
from backend.features.sales.replies import SalesReplies
from backend.features.sales.reply_kind import KindFound, SalesKind, temper
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from tests.test_sales_ooo_unsubscribe import _answer, _other_direction
from tests.test_sales_reply_routing import HOST, NOW, FakeClassifier, sales_letter, secret
from tests.test_sales_switch import sales_switched_on

__all__ = ["sales_switched_on", "secret"]


async def test_optout_with_phone(session: AsyncSession) -> None:
    """Телефон в подписи не отменяет просьбу больше не писать."""
    address = f"ceo@{HOST}"
    phone = "+447700900123"
    request = "Please stop sending these emails."
    letter = await sales_letter(session)
    letter.next_action_at = NOW + timedelta(days=2)
    queued, sent = await _other_direction(session, letter)
    assert queued.status is MessageStatus.QUEUED
    assert all(item.next_action_at is not None for item in (letter, queued, sent))

    reply = await _answer(session, letter, f"{request}\n\nPhone: {phone}")
    assert reply.kind is ReplyKind.HUMAN
    assert reply.thread_id is not None
    assert request in reply.raw_body
    assert phone in reply.raw_body
    stops = select(SuppressionModel).where(SuppressionModel.email == address)
    assert await session.scalar(stops) is None
    assert not await reply_handoff.handed(session, reply.thread_id)

    found = temper(
        KindFound(SalesKind.UNSUBSCRIBE, 0.95, quote=request, phones=(phone,)),
        text=reply.raw_body,
        labels={},
    )
    assert found.phones == (phone,)
    classifier = FakeClassifier(found)
    hand_over = AsyncMock()
    sales = SalesReplies(session, classifier, hand_over=hand_over, threshold=0.8, now=NOW)

    handled = await sales.handle(reply.id)
    await session.flush()
    assert classifier.calls == 1
    assert handled.skipped is None
    assert (handled.kind, handled.route, handled.waits) == ("unsubscribe", "unsubscribe", False)
    assert handled.handoff_thread is None
    assert not handled.again
    handled = await sales.pass_on(handled)
    hand_over.assert_not_called()
    assert not handled.drafted

    await session.refresh(reply)
    assert reply.model_parse is not None
    assert reply.model_parse["phones"] == [phone]
    assert outcome.sales_closed_address(reply.model_parse)
    assert outcome.sales_review(reply.model_parse)[0] is False
    thread = await session.get(ThreadModel, reply.thread_id, populate_existing=True)
    assert thread is not None
    assert thread.status is ThreadStatus.UNSUBSCRIBED
    assert not await reply_handoff.handed(session, thread.id)
    drafts = select(AgentDraftModel.id).where(AgentDraftModel.reply_id == reply.id)
    assert await session.scalar(drafts) is None

    stop = (await session.scalars(stops)).one()
    assert stop.reason is SuppressionReason.UNSUBSCRIBED
    assert stop.stage is None
    assert stop.expires_at is None
    for stage in (Stage.SALES, Stage.DONORS):
        held = stops.where(SuppressionModel.holds(stage, NOW))
        assert await session.scalar(held) is stop

    for message in (letter, queued, sent):
        await session.refresh(message)
        assert message.next_action_at is None
    assert queued.status is MessageStatus.STOPPED
