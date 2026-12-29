"""Отказ относится к автору, успешная передача — ко всему диалогу продаж."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

import pytest
from backend.features.core.domain import ReplyKind, Stage, ThreadStatus
from backend.features.core.models.outreach import ReplyModel, ThreadModel
from backend.features.letters.followups import send_due
from backend.features.outreach.threads import ThreadState, review_of, summarize
from backend.features.replies.pipeline import Inbox
from backend.features.sales.reply_kind import KindFound, SalesKind
from sqlalchemy.ext.asyncio import AsyncSession
from tests.test_sales_handoff_rows import SENT_AT, answer, sales_dialog
from tests.test_sales_later_reply_settles import TALK, _sales, _state
from tests.test_sales_reply_order import (
    DUE,
    HOST,
    LEAD,
    QUESTION,
    _accept,
    _first_letter,
    _question,
)
from tests.test_sales_reply_routing import NOW, secret
from tests.test_sales_switch import sales_switched_on

__all__ = ["sales_switched_on", "secret"]

pytestmark = pytest.mark.usefixtures("sales_switched_on", "secret")


@pytest.mark.parametrize(
    ("sender", "waiting"),
    [(f"office@{HOST}", True), (LEAD, False)],
    ids=["secretary", "director"],
)
@pytest.mark.parametrize(
    ("kind", "text"),
    [(SalesKind.NOT_INTERESTED, "Не интересно."), (SalesKind.NOT_NOW, "Не сейчас.")],
)
async def test_refusal_only_settles_the_senders_question(
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    sender: str,
    waiting: bool,
    kind: SalesKind,
    text: str,
) -> None:
    letter, box = await _first_letter(session, monkeypatch)
    [outgoing] = box.calls
    incoming = _question(outgoing, "director")
    found = KindFound(SalesKind.QUESTION, 0.95, quote=QUESTION)
    question = await _accept(session, letter, incoming, found, NOW + timedelta(minutes=1))
    before = dict(question.model_parse or {})
    assert question.from_email == LEAD
    assert review_of(question, Stage.SALES).waiting is True
    refusal = replace(incoming, message_id=f"<refusal@{HOST}>", from_email=sender, text=text)
    got = await Inbox(session, now=NOW + timedelta(minutes=2)).accept(refusal)
    assert got.kind is ReplyKind.HUMAN
    assert got.reply_id is not None
    await session.commit()
    later = await session.get(ReplyModel, got.reply_id)
    assert later is not None
    assert later.thread_id == question.thread_id == letter.thread_id
    assert later.id > question.id
    assert later.from_email == sender
    handled = await _sales(session, KindFound(kind, 0.95, quote=text)).handle(later.id)
    await session.commit()

    assert (handled.route, handled.waits) == ("closed", False)
    await session.refresh(question)
    await session.refresh(later)
    assert review_of(question, Stage.SALES).waiting is waiting
    assert review_of(later, Stage.SALES).waiting is False
    if waiting:
        assert question.model_parse == before
    expected = ThreadState.SALES_PENDING if waiting else ThreadState.REPLIED
    assert summarize([letter], [question, later], Stage.SALES).state is expected
    thread = await session.get(ThreadModel, letter.thread_id)
    assert thread is not None
    await session.refresh(thread)
    assert thread.status is ThreadStatus.CLOSED
    report = await send_due(session, transport=box, limit=1, now=DUE)
    await session.refresh(letter)
    assert report.sent == 0
    assert box.calls == [outgoing]
    assert letter.next_action_at is None


async def test_handoff_settles_another_authors_question(session: AsyncSession) -> None:
    dialog = await sales_dialog(session, text=QUESTION)
    found = KindFound(SalesKind.QUESTION, 0.95, quote=QUESTION)
    first = await _sales(session, found).handle(dialog.reply.id)
    assert first.waits is True
    later = await answer(
        session,
        dialog.thread,
        dialog.message,
        "Ring me on Thursday",
        at=SENT_AT + timedelta(hours=50),
        sender="office@acme.example.test",
    )
    assert later.from_email != dialog.reply.from_email
    queued: list[int] = []
    sales = _sales(session, TALK, queued)
    handled = await sales.handle(later.id)
    await session.commit()
    assert await _state(session, dialog) is ThreadState.SALES_PENDING
    assert review_of(dialog.reply, Stage.SALES).waiting is True
    after = await sales.pass_on(handled)
    assert after.waits is False
    assert len(queued) == 1
    await session.refresh(dialog.reply)
    assert review_of(dialog.reply, Stage.SALES).waiting is False
    assert await _state(session, dialog) is ThreadState.REPLIED
