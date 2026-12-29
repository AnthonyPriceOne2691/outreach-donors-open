"""Живые ответы и сообщения о недоставке на синтетических письмах."""

from __future__ import annotations

import pytest
from backend.features.core.domain import MessageStatus, ReplyKind, ThreadStatus
from backend.features.core.models.donor import ContactModel
from backend.features.core.models.ops import SuppressionModel
from backend.features.core.models.outreach import MessageModel, ReplyModel, ThreadModel
from backend.features.replies import classify, outcome
from backend.features.replies.inbound import Incoming
from backend.features.replies.pipeline import Inbox
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from tests import test_replies_inbox as inbox_cases

sent = inbox_cases.sent
AUTO = {"Auto-Submitted": "auto-replied"}
EDITOR = "editor@publisher.example"


def _letter(
    text: str,
    *,
    subject: str = "Re: Publication terms",
    sender: str = EDITOR,
    headers: dict[str, str] | None = None,
) -> Incoming:
    return Incoming(
        message_id="<answer@publisher.example>",
        to=("inbox@sender.example",),
        from_email=sender,
        subject=subject,
        text=text,
        headers=headers or {},
    )


@pytest.mark.parametrize(
    "subject",
    [
        "Re: Delivery failed",
        "RE: Delivery failed",
        "Re[2]: Undeliverable",
        "AW: Unzustellbar",
        "Ответ на вопрос о Delivery failed",
        "Re: Mail delivery failure",
        "Re: Не удалось доставить письмо",
    ],
)
def test_human_reply_keeps_address(subject: str) -> None:
    letter = _letter("Please send the revised draft.\n\n> 550 5.1.1 user unknown", subject=subject)
    got = classify.classify(letter)
    assert got.kind is ReplyKind.HUMAN, got.rule
    decision = outcome.decide(got.kind)
    assert decision.stop_chain
    assert decision.needs_review
    assert not decision.mark_contact_dead
    assert not decision.suppress_email


@pytest.mark.parametrize(
    ("subject", "sender", "headers", "text"),
    [
        ("Delivery failed", EDITOR, {}, ""),
        ("Delivery Status Notification (Failure)", EDITOR, {}, ""),
        ("Re: Delivery failed", "mailer-daemon@publisher.example", {}, ""),
        ("Re: Delivery failed", "postmaster@publisher.example", {}, ""),
        ("Re: Delivery failed", EDITOR, {"X-Failed-Recipients": EDITOR}, ""),
        (
            "Re: Terms",
            EDITOR,
            {"Content-Type": "multipart/report; report-type=delivery-status"},
            "",
        ),
        ("Re: Terms", "mailer-daemon@publisher.example", {}, "550 5.1.1 user unknown"),
        ("Re: Terms", EDITOR, {"Return-Path": "<>"}, "550 5.1.1 user unknown"),
    ],
)
def test_real_delivery_failure(
    subject: str, sender: str, headers: dict[str, str], text: str
) -> None:
    got = classify.classify(_letter(text, subject=subject, sender=sender, headers=headers))
    assert got.kind is ReplyKind.BOUNCE, got.rule
    assert outcome.decide(got.kind).mark_contact_dead


@pytest.mark.parametrize(
    "text",
    [
        "The page is no longer active",
        "The email settings page is no longer active.",
        "The email settings\npage is no longer active.",
        "The mailbox settings page is not monitored.",
        "The email verification link is no longer valid.",
        "Страница настроек почты больше не активна.",
        "Страница настроек электронной почты больше не активна.",
        "Страница настроек почтового ящика больше не активна.",
        "The email settings page is no longer in service.",
        "The page is no longer monitored.",
        "The website is not monitored.",
        "Страница больше не активна.",
        "The mailbox is available. The page is no longer active.",
        "The mailbox is active, but the page is no longer active.",
        "The page is no longer active.\n\n> This mailbox is no longer active.",
    ],
)
def test_inactive_page_is_not_a_dead_mailbox(text: str) -> None:
    got = classify.classify(_letter(text, headers=AUTO))
    assert got.kind is ReplyKind.AUTO_REPLY, got.rule
    assert got.rule == classify.BY_HEADERS
    decision = outcome.decide(got.kind)
    assert not decision.mark_contact_dead
    assert not decision.stop_chain


@pytest.mark.parametrize(
    "text",
    [
        "This mailbox is no longer active",
        "This email mailbox is no longer active.",
        "The settings page is available. This mailbox is no longer active.",
        "The email settings page is no longer active. This inbox is not monitored.",
        "This email address is no longer in use.",
        "This mailbox is no longer in service.",
        "This mailbox is no longer in\nservice.",
        "Электронная почта больше не активна.",
        "Этот почтовый ящик больше не обслуживается.",
        "Страница настроек почты доступна. Этот ящик больше не активен.",
        "This inbox is not monitored.",
        "This mailbox is no longer\nactive.",
        "The page is no longer active. This mailbox is no longer active.",
        "This address has been disabled.",
        "Этот ящик больше не используется.",
        "I am no longer with the company.",
        "The editor has left the company.",
        "Сотрудник уволился.",
    ],
)
def test_dead_mailbox_remains_a_bounce(text: str) -> None:
    got = classify.classify(_letter(text, headers=AUTO))
    assert got.kind is ReplyKind.BOUNCE, got.rule
    assert got.rule == classify.DEAD_MAILBOX
    assert outcome.decide(got.kind).mark_contact_dead


def test_robot_describes_its_own_unread_mailbox() -> None:
    letter = _letter("This mailbox is not monitored.", sender="noreply@publisher.example")
    got = classify.classify(letter)
    assert got.kind is ReplyKind.AUTO_REPLY
    assert not outcome.decide(got.kind).mark_contact_dead


async def test_inbox_keeps_answering_contact(session: AsyncSession, sent: MessageModel) -> None:
    """Живой ответ сохраняется, исходный контакт остаётся доступным."""
    contact = await session.get(ContactModel, sent.contact_id)
    assert contact is not None
    previous_status = contact.verification_status
    assert previous_status != "bounced"
    assert sent.status is MessageStatus.SENT
    incoming = inbox_cases.reply_from(
        sent,
        "Please send the revised draft. We can publish on Tuesday.",
        labelled=False,
        in_reply_to=sent.internet_message_id,
        subject="Re: Delivery failed",
    )
    got = await Inbox(session, now=inbox_cases.NOW).accept(incoming)
    assert got.bound
    assert not got.duplicate
    assert got.reply_id is not None
    assert got.kind is ReplyKind.HUMAN
    assert got.needs_review
    assert got.to_parse == got.reply_id
    await session.flush()
    await session.refresh(contact)
    await session.refresh(sent)
    reply = await session.get(ReplyModel, got.reply_id, populate_existing=True)
    assert reply is not None
    assert reply.kind is ReplyKind.HUMAN
    assert reply.message_id == sent.id
    assert reply.thread_id == sent.thread_id
    assert contact.email == incoming.from_email
    assert contact.verification_status == previous_status
    assert contact.last_replied_at == inbox_cases.NOW
    assert sent.status is MessageStatus.SENT
    thread = await session.get(ThreadModel, sent.thread_id, populate_existing=True)
    assert thread is not None
    assert thread.status is ThreadStatus.REPLIED
    held = await session.scalar(
        select(func.count())
        .select_from(SuppressionModel)
        .where(SuppressionModel.email == contact.email)
    )
    assert held == 0
