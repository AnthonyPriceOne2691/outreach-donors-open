"""Повторная проверка отказа от приёма письма до решения в диалоге продаж.

База стенда, выдуманные письма, подставные классификатор и очереди.
Цитата модели может содержать только отказ, а вопрос остаётся в теле письма.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from backend.features.core.domain import ReplyKind, Stage, ThreadStatus
from backend.features.core.models.outreach import MessageModel, ReplyModel, ThreadModel
from backend.features.letters.followups import Chain
from backend.features.outreach.threads import review_of
from backend.features.sales.reply_handoff import handed
from backend.features.sales.reply_kind import KindFound, SalesKind
from backend.workers import sales_jobs
from sqlalchemy.ext.asyncio import AsyncSession
from tests.test_sales_agent_stage import sales_on
from tests.test_sales_ooo_unsubscribe import _answer, _suppressions
from tests.test_sales_reply_draft import Queues, queues
from tests.test_sales_reply_kind import _job_body_on_test_base
from tests.test_sales_reply_routing import HOST, NOW, FakeClassifier, sales_letter, secret
from tests.test_sales_switch import sales_switched_on

__all__ = ["queues", "sales_on", "sales_switched_on", "secret"]

pytestmark = pytest.mark.usefixtures("sales_on", "sales_switched_on", "secret", "queues")


async def _handled(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, body: str, found: KindFound
) -> tuple[MessageModel, ReplyModel, ThreadModel, dict[str, Any]]:
    letter = await sales_letter(session)
    letter.next_action_at = NOW + timedelta(days=1)
    await session.flush()
    reply = await _answer(session, letter, body)
    assert reply.kind is ReplyKind.HUMAN
    await session.commit()
    classifier = FakeClassifier(found)
    _job_body_on_test_base(monkeypatch, session, classifier)
    report = await sales_jobs.handle(reply.id)
    assert classifier.calls == 1
    await session.refresh(reply)
    await session.refresh(letter)
    thread = await session.get(ThreadModel, reply.thread_id)
    assert thread is not None
    await session.refresh(thread)
    snapshot = reply.model_parse or {}
    assert snapshot["kind"] == report["kind"] == found.kind.value
    assert snapshot["route"] == report["route"]
    assert snapshot["waits"] is report["waits"]
    assert snapshot["reason"] == report["reason"]
    return letter, reply, thread, report


@pytest.mark.parametrize(
    ("kind", "quote", "body"),
    [
        (SalesKind.NOT_INTERESTED, "No thanks", "No thanks, but how much does it cost?"),
        (SalesKind.NOT_NOW, "Not now", "Not now, but please send details."),
        (SalesKind.NOT_NOW, "Not now", "> Can we talk?\nNot now. Please share your rates."),
    ],
    ids=["refusal-question", "not-now-request", "request-below-quote"],
)
async def test_request_in_body_reaches_manager_without_followup(
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    queues: Queues,
    kind: SalesKind,
    quote: str,
    body: str,
) -> None:
    found = KindFound(kind, 0.95, quote=quote)
    letter, reply, thread, report = await _handled(session, monkeypatch, body, found)

    assert (report["route"], report["waits"]) == ("manual", True)
    assert thread.status in (ThreadStatus.OPEN, ThreadStatus.REPLIED)
    review = review_of(reply, Stage.SALES)
    assert review.waiting is True
    assert review.reason == report["reason"]
    assert "вопрос или просьба" in str(review.reason)
    assert "решает человек" in str(review.reason)
    assert queues.drafts() == {"runs": [], "sales": []}
    assert not await handed(session, thread.id)
    assert letter.next_action_at is None
    chain = Chain(session, now=NOW + timedelta(days=2), extra=(Stage.SALES,))
    assert await chain.claim() is None


@pytest.mark.parametrize(
    ("kind", "body"),
    [
        (SalesKind.NOT_INTERESTED, "No thanks."),
        (SalesKind.NOT_NOW, "Please come back in March."),
        (SalesKind.NOT_INTERESTED, "No thanks.\n> Could you send details?"),
    ],
    ids=["plain-refusal", "come-back-in-march", "question-only-in-quote"],
)
async def test_refusal_without_own_request_closes_dialog(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, kind: SalesKind, body: str
) -> None:
    found = KindFound(kind, 0.95, quote=body.splitlines()[0])
    _, reply, thread, report = await _handled(session, monkeypatch, body, found)

    assert (report["route"], report["waits"]) == ("closed", False)
    assert thread.status is ThreadStatus.CLOSED
    assert not review_of(reply, Stage.SALES).waiting
    assert await _suppressions(session) == []


async def test_unsubscribe_still_closes_address(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = "Please stop sending these emails."
    found = KindFound(SalesKind.UNSUBSCRIBE, 0.95, quote=body)
    letter, _, thread, report = await _handled(session, monkeypatch, body, found)

    assert (report["route"], report["waits"]) == ("unsubscribe", False)
    assert thread.status is ThreadStatus.UNSUBSCRIBED
    assert await _suppressions(session) == [(f"ceo@{HOST}", None)]
    assert letter.next_action_at is None


async def test_phone_in_refusal_signature_does_not_trigger_handoff(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    phone = "+1 202 555 0142"
    body = f"No thanks.\n-- \n{phone}"
    found = KindFound(SalesKind.NOT_INTERESTED, 0.95, quote="No thanks", phones=(phone,))
    _, reply, thread, report = await _handled(session, monkeypatch, body, found)

    assert (reply.model_parse or {})["phones"] == [phone]
    assert (report["route"], report["waits"]) == ("closed", False)
    assert thread.status is ThreadStatus.CLOSED
    assert not await handed(session, thread.id)


@pytest.mark.parametrize("body", ["Yes", "OK"])
async def test_short_positive_answer_waits_for_human(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, body: str
) -> None:
    found = KindFound(SalesKind.INTERESTED, 0.95, quote=body)
    _, reply, thread, report = await _handled(session, monkeypatch, body, found)

    assert (report["route"], report["waits"]) == ("agent", True)
    assert review_of(reply, Stage.SALES).waiting is True
    assert thread.status in (ThreadStatus.OPEN, ThreadStatus.REPLIED)
    assert not await handed(session, thread.id)
