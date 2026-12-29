"""Английские ответы продаж — передача по телефону и сбой разбора без дублей."""

from __future__ import annotations

from functools import partial
from unittest.mock import AsyncMock

import pytest
from backend.features.core.domain import ReplyKind
from backend.features.core.models.agent import AgentDraftModel
from backend.features.core.models.outreach import ReplyModel
from backend.features.replies import outcome
from backend.features.sales import handoff
from backend.features.sales.handoff_card import card_of
from backend.features.sales.models import SalesHandoffModel, SalesLeadModel
from backend.features.sales.reply_kind import KindFound, SalesKind, temper
from backend.workers import sales_jobs
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from tests.test_sales_referral import COLLEAGUE, _answer, _origin
from tests.test_sales_reply_handoff import AT, _job_on_test_base
from tests.test_sales_reply_routing import FakeClassifier, sales_letter, secret
from tests.test_sales_switch import sales_switched_on

__all__ = ["sales_switched_on", "secret"]

PHONE = "+447700900124"
REQUEST = "Please contact my colleague"
ANSWER = f"{REQUEST} at {COLLEAGUE} or call {PHONE}."


async def _run_twice(
    monkeypatch: pytest.MonkeyPatch,
    session: AsyncSession,
    reply: ReplyModel,
    found: KindFound,
    lead_id: int,
) -> list[int]:
    """Две задачи для одного ответа. Передача записывается в БД, очередь остаётся локальной."""
    queued: list[int] = []
    start = partial(handoff.start, enqueue=queued.append, now=lambda: AT)
    _job_on_test_base(monkeypatch, session, found, start, [])
    classifier = FakeClassifier(found)
    monkeypatch.setattr(sales_jobs, "KindClient", lambda: classifier)
    draft = AsyncMock()
    monkeypatch.setattr(sales_jobs.agent_jobs, "after_parse", draft)
    monkeypatch.setattr(sales_jobs, "build_verifier", lambda _http: pytest.fail("проверка адреса"))

    assert reply.kind is ReplyKind.HUMAN
    assert reply.thread_id is not None
    assert await session.scalar(select(SalesHandoffModel.id)) is None
    leads = select(SalesLeadModel.id)
    drafts = select(AgentDraftModel.id).where(AgentDraftModel.reply_id == reply.id)
    replies = select(ReplyModel.id).where(ReplyModel.thread_id == reply.thread_id)
    assert (await session.scalars(leads)).all() == [lead_id]

    first = await sales_jobs.handle(reply.id)
    await session.refresh(reply)
    snapshot = reply.model_parse
    assert snapshot is not None
    assert first["kind"] == found.kind.value
    assert snapshot["kind"] == found.kind.value
    assert snapshot["route"] == first["route"]
    assert snapshot["waits"] is first["waits"]
    assert (await session.scalars(leads)).all() == [lead_id]
    assert await session.scalar(drafts) is None
    draft.assert_not_called()
    initial_queue = queued.copy()

    again = await sales_jobs.handle(reply.id)
    assert again == {"reply": reply.id, "skipped": "уже разобран"}
    assert classifier.calls == 1
    assert queued == initial_queue
    await session.refresh(reply)
    assert reply.model_parse == snapshot
    assert (await session.scalars(replies)).all() == [reply.id]
    assert (await session.scalars(leads)).all() == [lead_id]
    assert await session.scalar(drafts) is None
    draft.assert_not_called()
    return queued


async def test_contact_with_phone(
    monkeypatch: pytest.MonkeyPatch,
    session: AsyncSession,
) -> None:
    """Телефон рядом с адресом коллеги ведёт к одной передаче исходного диалога."""
    letter = await sales_letter(session)
    origin = await _origin(session, letter)
    reply = await _answer(session, letter, ANSWER)
    assert origin.email != COLLEAGUE
    assert COLLEAGUE in reply.raw_body
    assert PHONE in reply.raw_body
    found = temper(
        KindFound(SalesKind.REFERRAL, 0.95, quote=REQUEST, contact=COLLEAGUE, phones=(PHONE,)),
        text=reply.raw_body,
        labels={},
    )
    assert found.kind is SalesKind.REFERRAL
    assert found.contact == COLLEAGUE
    assert found.phones == (PHONE,)

    queued = await _run_twice(monkeypatch, session, reply, found, origin.id)

    snapshot = reply.model_parse or {}
    assert snapshot["route"] == "handoff"
    assert outcome.sales_review(snapshot)[0] is False
    row = (await session.scalars(select(SalesHandoffModel))).one()
    assert (row.thread_id, row.lead_id) == (reply.thread_id, origin.id)
    assert queued == [row.id]
    card = await card_of(session, row)
    assert card.reply_id == reply.id
    assert COLLEAGUE in card.reply_text
    assert card.phones == (PHONE,)


async def test_same_phone_in_two_formats(
    monkeypatch: pytest.MonkeyPatch,
    session: AsyncSession,
) -> None:
    """Один телефон в ответе и подписи сохраняется в первом написании."""
    first = "+44 7700 900124"
    assert first != PHONE
    assert first.replace(" ", "") == PHONE
    text = f"{REQUEST} at {COLLEAGUE} or call {first}.\n\n-- \nSales Team\nPhone: {PHONE}"
    letter = await sales_letter(session)
    origin = await _origin(session, letter)
    reply = await _answer(session, letter, text)
    assert reply.raw_body.index(first) < reply.raw_body.index(PHONE)
    found = temper(
        KindFound(
            SalesKind.REFERRAL,
            0.95,
            quote=REQUEST,
            contact=COLLEAGUE,
            phones=(first, PHONE),
        ),
        text=reply.raw_body,
        labels={},
    )
    assert found.kind is SalesKind.REFERRAL
    assert found.phones == (first,)

    queued = await _run_twice(monkeypatch, session, reply, found, origin.id)

    snapshot = reply.model_parse or {}
    assert snapshot["route"] == "handoff"
    assert snapshot["phones"] == [first]
    assert outcome.sales_review(snapshot)[0] is False
    row = (await session.scalars(select(SalesHandoffModel))).one()
    assert (row.thread_id, row.lead_id) == (reply.thread_id, origin.id)
    assert queued == [row.id]
    card = await card_of(session, row)
    assert card.reply_id == reply.id
    assert card.phones == (first,)


async def test_two_different_phones_are_kept(
    monkeypatch: pytest.MonkeyPatch,
    session: AsyncSession,
) -> None:
    """Разные телефоны в ответе и подписи остаются в одной карточке."""
    second = "+44 7700 900125"
    assert second.replace(" ", "") != PHONE
    text = f"{ANSWER}\n\n-- \nSales Team\nPhone: {second}"
    letter = await sales_letter(session)
    origin = await _origin(session, letter)
    reply = await _answer(session, letter, text)
    assert reply.raw_body.index(PHONE) < reply.raw_body.index(second)
    found = temper(
        KindFound(
            SalesKind.REFERRAL,
            0.95,
            quote=REQUEST,
            contact=COLLEAGUE,
            phones=(PHONE, second),
        ),
        text=reply.raw_body,
        labels={},
    )
    assert found.kind is SalesKind.REFERRAL
    assert found.phones == (PHONE, second)

    queued = await _run_twice(monkeypatch, session, reply, found, origin.id)

    snapshot = reply.model_parse or {}
    assert snapshot["route"] == "handoff"
    assert snapshot["phones"] == [PHONE, second]
    assert outcome.sales_review(snapshot)[0] is False
    row = (await session.scalars(select(SalesHandoffModel))).one()
    assert (row.thread_id, row.lead_id) == (reply.thread_id, origin.id)
    assert queued == [row.id]
    card = await card_of(session, row)
    assert card.reply_id == reply.id
    assert card.phones == (PHONE, second)


async def test_parse_failure_no_draft(
    monkeypatch: pytest.MonkeyPatch,
    session: AsyncSession,
) -> None:
    """Сбой разбора оставляет ответ человеку без черновика и повторной обработки."""
    letter = await sales_letter(session)
    origin = await _origin(session, letter)
    reply = await _answer(session, letter, ANSWER)
    found = KindFound(SalesKind.PARSE_FAILED, 0.0, notes=("сбой разбора ответа",))

    queued = await _run_twice(monkeypatch, session, reply, found, origin.id)

    snapshot = reply.model_parse or {}
    assert snapshot["kind"] == SalesKind.PARSE_FAILED.value
    assert snapshot["route"] == "manual"
    assert outcome.sales_review(snapshot)[0] is True
    assert queued == []
    assert await session.scalar(select(SalesHandoffModel.id)) is None
