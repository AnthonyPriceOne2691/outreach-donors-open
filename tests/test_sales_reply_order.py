"""Ответ человека останавливает добивки своего диалога продаж.

Стенд собирает настоящую цепочку на выдуманных данных. Подставной транспорт
запоминает каждую попытку передачи письма. В сценарии гонки ответ поступает
между фиксацией строки добивки и штатной проверкой её отправки.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

import pytest
from backend.features.core.domain import MessageStatus, ReplyKind, Stage, ThreadStatus
from backend.features.core.models.outreach import MessageModel, ReplyModel, ThreadModel
from backend.features.letters.followups import send_due
from backend.features.letters.sending import SendOutcome, Sending
from backend.features.letters.transport import Outgoing
from backend.features.outreach.threads import review_of
from backend.features.replies.inbound import Incoming
from backend.features.replies.pipeline import Inbox
from backend.features.sales.replies import SalesReplies
from backend.features.sales.reply_kind import KindFound, SalesKind
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from tests import test_sales_send_world as w
from tests.test_sales_followup_texts import EVERY, Recorder, _build, _chain, _links
from tests.test_sales_reply_routing import NOW, FakeClassifier, sales_letter, secret
from tests.test_sales_switch import sales_switched_on

__all__ = ["sales_switched_on", "secret"]

pytestmark = pytest.mark.usefixtures("sales_switched_on", "secret")

HOST = "reply-order.example.test"
LEAD = f"anna@{HOST}"
QUESTION = "How much does the monthly plan cost?"
DUE = NOW + timedelta(days=14)


class Outbox:
    """Транспорт стенда без внешней почты и DNS."""

    name = "null"
    real = False

    def __init__(self) -> None:
        self.calls: list[Outgoing] = []

    async def send(self, outgoing: Outgoing) -> str:
        self.calls.append(outgoing)
        return f"null-{outgoing.message_id}"


async def _first_letter(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> tuple[MessageModel, Outbox]:
    world = await w.world(session, monkeypatch)
    await _chain(session, world)
    await w.lead(session, world.hypothesis_id, LEAD)
    await _build(session, world, Recorder(EVERY))
    [link] = await _links(session)
    letter = (
        await session.scalars(
            select(MessageModel).where(
                MessageModel.thread_id == link.thread_id, MessageModel.step == 0
            )
        )
    ).one()
    assert letter.status is MessageStatus.QUEUED
    box = Outbox()
    await Sending(session, box, now=NOW).send(letter.id)
    await session.refresh(letter)
    [outgoing] = box.calls
    assert outgoing.to == LEAD
    assert outgoing.reply_to is not None
    assert letter.status is MessageStatus.SENT
    assert letter.internet_message_id == outgoing.internet_message_id
    assert letter.next_action_at is not None
    assert NOW < letter.next_action_at <= DUE
    return letter, box


def _question(outgoing: Outgoing, scenario: str) -> Incoming:
    assert outgoing.reply_to is not None
    incoming = Incoming(
        message_id=f"<question@{HOST}>",
        to=(outgoing.reply_to,),
        from_email=LEAD,
        subject=f"Re: {outgoing.subject}",
        text=QUESTION,
    )
    if scenario == "another-address":
        return replace(incoming, from_email=f"office@{HOST}")
    if scenario == "forwarded":
        return replace(
            incoming,
            from_email=f"colleague@{HOST}",
            to=(outgoing.from_email,),
            subject=f"Fwd: {outgoing.subject}",
            text=f"{QUESTION}\n\n---------- Forwarded message ----------\n> {outgoing.body}",
            in_reply_to=f"<forward@{HOST}>",
            references=(outgoing.internet_message_id,),
        )
    if scenario == "changed-subject":
        return replace(
            incoming,
            subject="Budget for the next quarter",
            to=(outgoing.from_email,),
            in_reply_to=outgoing.internet_message_id,
        )
    return incoming


async def _accept(
    session: AsyncSession,
    letter: MessageModel,
    incoming: Incoming,
    found: KindFound,
    moment: datetime,
) -> ReplyModel:
    got = await Inbox(session, now=moment).accept(incoming)
    assert got.kind is ReplyKind.HUMAN
    assert got.reply_id is not None
    assert (got.to_sales, got.to_parse) == (got.reply_id, None)
    await session.commit()
    reply = await session.get(ReplyModel, got.reply_id)
    assert reply is not None
    assert reply.thread_id == letter.thread_id
    classifier = FakeClassifier(found)
    sales = SalesReplies(session, classifier, threshold=0.8, now=moment)
    handled = await sales.handle(reply.id)
    assert classifier.calls == 1
    assert handled.waits is True
    await session.commit()
    await session.refresh(reply)
    assert (reply.model_parse or {})["kind"] == found.kind.value
    return reply


async def _receive_question(
    session: AsyncSession,
    letter: MessageModel,
    outgoing: Outgoing,
    scenario: str,
    moment: datetime,
) -> ReplyModel:
    incoming = _question(outgoing, scenario)
    found = KindFound(SalesKind.QUESTION, 0.95, quote=QUESTION)
    question = await _accept(session, letter, incoming, found, moment)
    assert review_of(question, Stage.SALES).waiting is True
    if scenario == "question-then-thanks":
        thanks = replace(incoming, message_id=f"<thanks@{HOST}>", text="thanks")
        # В классификаторе нет отдельного вида для нейтральной благодарности.
        neutral = KindFound(SalesKind.PARSE_FAILED, 0.0, quote="thanks")
        second = await _accept(session, letter, thanks, neutral, moment + timedelta(seconds=1))
        assert second.id > question.id
        assert second.thread_id == question.thread_id
        assert second.raw_body == "thanks"
    return question


async def _other_state(session: AsyncSession, thread_id: int) -> tuple[Any, ...]:
    status = (
        await session.execute(select(ThreadModel.status).where(ThreadModel.id == thread_id))
    ).scalar_one()
    messages = await session.execute(
        select(
            MessageModel.id,
            MessageModel.status,
            MessageModel.next_action_at,
            MessageModel.sent_at,
            MessageModel.body,
        )
        .where(MessageModel.thread_id == thread_id)
        .order_by(MessageModel.id)
    )
    replies = await session.scalars(
        select(ReplyModel.id).where(ReplyModel.thread_id == thread_id).order_by(ReplyModel.id)
    )
    return status, tuple(messages.all()), tuple(replies.all())


async def test_without_reply_the_same_chain_reaches_transport(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Контроль доступности ящика, окна, политики и текста добивки."""
    letter, box = await _first_letter(session, monkeypatch)
    report = await send_due(session, transport=box, limit=1, now=DUE)
    assert report.sent == 1
    first, reminder = box.calls
    assert first.message_id == letter.id
    assert reminder.message_id != first.message_id
    assert reminder.to == first.to == LEAD
    assert reminder.in_reply_to == first.internet_message_id
    queued = await session.get(MessageModel, reminder.message_id)
    assert queued is not None
    assert (queued.thread_id, queued.step, queued.status) == (
        letter.thread_id,
        1,
        MessageStatus.SENT,
    )


@pytest.mark.parametrize(
    "scenario",
    ["queued", "another-address", "question-then-thanks", "forwarded", "changed-subject"],
)
async def test_reply_stops_only_its_chain_and_keeps_question_for_manager(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, scenario: str
) -> None:
    letter, box = await _first_letter(session, monkeypatch)
    [outgoing] = box.calls
    other = await sales_letter(session)
    assert other.thread_id is not None
    assert other.thread_id != letter.thread_id
    other.next_action_at = DUE + timedelta(days=7)
    await session.commit()
    before = await _other_state(session, other.thread_id)
    questions: list[ReplyModel] = []

    if scenario == "queued":
        original_send = Sending.send

        async def receive_before_send(
            postman: Sending, message_id: int, **kwargs: Any
        ) -> SendOutcome:
            reminder = await session.get(MessageModel, message_id)
            assert reminder is not None
            assert (reminder.thread_id, reminder.step, reminder.status) == (
                letter.thread_id,
                1,
                MessageStatus.QUEUED,
            )
            assert not questions
            questions.append(await _receive_question(session, letter, outgoing, scenario, DUE))
            return await original_send(postman, message_id, **kwargs)

        monkeypatch.setattr(Sending, "send", receive_before_send)
    else:
        moment = NOW + timedelta(minutes=1)
        questions.append(await _receive_question(session, letter, outgoing, scenario, moment))
        await session.refresh(letter)
        assert letter.next_action_at is None

    report = await send_due(session, transport=box, limit=1, now=DUE)
    [question] = questions
    assert box.calls == [outgoing], "после ответа транспорт получил добивку"
    assert report.sent == 0
    await session.refresh(letter)
    assert letter.next_action_at is None, "проход восстановил срок после ответа"
    await session.refresh(question)
    assert QUESTION in question.raw_body
    review = review_of(question, Stage.SALES)
    assert review.waiting is True
    assert "задал вопрос" in str(review.reason)
    thread = await session.get(ThreadModel, letter.thread_id)
    assert thread is not None
    await session.refresh(thread)
    assert thread.status in (ThreadStatus.OPEN, ThreadStatus.REPLIED)
    assert await _other_state(session, other.thread_id) == before
    sent = await session.scalars(
        select(MessageModel.id).where(
            MessageModel.thread_id == letter.thread_id,
            MessageModel.status == MessageStatus.SENT,
        )
    )
    assert list(sent) == [letter.id]
