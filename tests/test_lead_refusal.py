"""«В отказ» у лида рекламодателя (слово владельца 25.11.2026).

Отказ рекламодателя («thanks, not interested») висел в «Диалогах с рекламодателями» как
«лид — ждёт человека», а снять его можно было только «Взять в работу» — с передачей в CRM.
Проверяется: отказ снимает ответ с ожидания и в CRM не уходит; переписка — «лид в отказе», карточка
ответа называет решение; взять или передать лид в отказе нельзя, и в выгрузку он не попадает;
повтор, взятый лид и ответ донора — отказ словами; кто и когда — в журнале. Лид, припаркованный
моделью (ему пишет система), человек берёт или отправляет в отказ, снимая нашу метку.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import timedelta
from typing import Any

import pytest
from backend.config import outreach as outreach_cfg
from backend.features.core.domain import AuditAction, ReplyDecision, UserRole
from backend.features.core.models.access import AuditLogModel, UserModel
from backend.features.core.models.outreach import ReplyModel
from backend.features.replies import lead_handoff, lead_refusal
from backend.features.replies.pipeline import Inbox
from backend.features.replies.repository import LeadError, ReplyRepository
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from tests.conftest import bearer
from tests.test_lead_handoff import hook, queue
from tests.test_letter_draft import FakeQueue
from tests.test_letters_advertisers import NOW, SECRET, answer_to, sent_offer
from tests.test_replies_inbox import inbound_secret, reply_from, sent

__all__ = ["hook", "inbound_secret", "queue", "sent"]  # фикстуры — отсюда их видит pytest

MakeUser = Callable[..., Awaitable[UserModel]]
SignIn = Callable[..., Awaitable[str]]
REFUSAL = "Thanks for the offer, but we are not interested right now."


@pytest.fixture
async def token(make_user: MakeUser, sign_in: SignIn) -> str:
    await make_user("анна@site-sample.com", role=UserRole.ADMIN)
    return await sign_in("анна@site-sample.com")


async def _refusal(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> ReplyModel:
    """Ответ рекламодателя на оффер — лид, который ждёт человека."""
    monkeypatch.setattr(outreach_cfg, "INBOUND_SECRET", SECRET)
    got = await Inbox(session, now=NOW).accept(answer_to(await sent_offer(session), REFUSAL))
    await session.commit()
    assert got.reply_id is not None
    reply = await session.get(ReplyModel, got.reply_id)
    assert reply is not None
    return reply


async def _two_answers(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> tuple[ReplyModel, ReplyModel]:
    """Собеседник написал дважды в одну переписку: оба ответа — лиды, оба ждут человека."""
    monkeypatch.setattr(outreach_cfg, "INBOUND_SECRET", SECRET)
    letter = await sent_offer(session)
    first = await Inbox(session, now=NOW).accept(answer_to(letter, "Who are you, exactly?"))
    later = replace(answer_to(letter, REFUSAL), message_id="<in-2@brand.test>")
    second = await Inbox(session, now=NOW + timedelta(hours=1)).accept(later)
    await session.commit()
    replies = [await session.get(ReplyModel, got.reply_id) for got in (first, second)]
    assert all(reply is not None for reply in replies)
    return replies[0], replies[1]  # type: ignore[return-value]


@pytest.mark.usefixtures("filled_legal", "hook")
class TestTheWholeConversation:
    """Решают переписку, а не письмо (01.12.2026): «В отказ» по последнему ответу
    оставлял ранний ждать человека, и диалог оставался «лид — ждёт человека»."""

    async def test_refusing_the_last_answer_refuses_the_earlier_one_too(
        self,
        client: AsyncClient,
        token: str,
        session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        first, last = await _two_answers(session, monkeypatch)
        first_id, last_id, thread_id = first.id, last.id, last.thread_id

        refused = await client.post(f"/api/replies/{last_id}/lead/refuse", headers=bearer(token))

        assert refused.status_code == 200, refused.text
        session.expire_all()
        earlier = await session.get(ReplyModel, first_id)
        assert earlier is not None
        assert (earlier.decision, earlier.reviewed_by) == (
            ReplyDecision.REFUSED,
            "анна@site-sample.com",
        )
        thread = await client.get(f"/api/threads/{thread_id}", headers=bearer(token))
        assert thread.json()["card"]["state"] == "lead_refused"

    async def test_taking_the_last_answer_takes_the_earlier_one_once(
        self,
        client: AsyncClient,
        token: str,
        session: AsyncSession,
        queue: FakeQueue,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        first, last = await _two_answers(session, monkeypatch)
        first_id, last_id, thread_id = first.id, last.id, last.thread_id

        taken = await client.post(f"/api/replies/{last_id}/lead", headers=bearer(token))

        assert taken.status_code == 200, taken.text
        session.expire_all()
        earlier = await session.get(ReplyModel, first_id)
        assert earlier is not None
        assert (earlier.reviewed_by, earlier.decision) == ("анна@site-sample.com", None)
        assert len(queue.kwargs) == 1, "в CRM уходит один лид — тот, что взяли кнопкой"
        thread = await client.get(f"/api/threads/{thread_id}", headers=bearer(token))
        assert thread.json()["card"]["state"] == "lead_taken"


@pytest.mark.usefixtures("filled_legal", "hook")
class TestRefuse:
    async def test_refused_lead_waits_for_nobody_and_goes_nowhere(
        self,
        client: AsyncClient,
        token: str,
        session: AsyncSession,
        queue: FakeQueue,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        reply = await _refusal(session, monkeypatch)
        before = await client.get(f"/api/threads/{reply.thread_id}", headers=bearer(token))
        assert before.json()["card"]["state"] == "lead"

        refused = await client.post(f"/api/replies/{reply.id}/lead/refuse", headers=bearer(token))

        assert refused.status_code == 200, refused.text
        assert refused.json()["reviewed_by"] == "анна@site-sample.com"
        assert queue.kwargs == []  # адрес CRM задан, а передачи нет
        after = (await client.get(f"/api/threads/{reply.thread_id}", headers=bearer(token))).json()
        assert after["card"]["state"] == "lead_refused"
        card = next(c for c in after["incoming"] if c["id"] == reply.id)
        assert (card["decision"], card["reviewed_by"]) == (
            ReplyDecision.REFUSED,
            "анна@site-sample.com",
        )
        assert card["reviewed_at"] is not None

    async def test_refused_lead_is_neither_taken_nor_sent_nor_exported(
        self,
        client: AsyncClient,
        token: str,
        session: AsyncSession,
        queue: FakeQueue,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        reply = await _refusal(session, monkeypatch)
        await client.post(f"/api/replies/{reply.id}/lead/refuse", headers=bearer(token))

        again = await client.post(f"/api/replies/{reply.id}/lead/refuse", headers=bearer(token))
        taken = await client.post(f"/api/replies/{reply.id}/lead", headers=bearer(token))
        sent_again = await client.post(f"/api/replies/{reply.id}/lead/send", headers=bearer(token))

        assert again.status_code == taken.status_code == sent_again.status_code == 409
        assert "уже в отказе: отказал анна@site-sample.com" in again.json()["detail"]
        assert "уже в отказе" in taken.json()["detail"]
        assert queue.kwargs == []
        assert await lead_handoff.lead_card(session, reply.id) is None
        assert await lead_handoff.leads(session) == []

    async def test_taken_lead_is_not_refused(
        self,
        client: AsyncClient,
        token: str,
        session: AsyncSession,
        queue: FakeQueue,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        reply = await _refusal(session, monkeypatch)
        await client.post(f"/api/replies/{reply.id}/lead", headers=bearer(token))

        refused = await client.post(f"/api/replies/{reply.id}/lead/refuse", headers=bearer(token))

        assert refused.status_code == 409
        assert "уже в работе: взял анна@site-sample.com" in refused.json()["detail"]
        await session.refresh(reply)
        assert reply.decision is None
        assert len(queue.kwargs) == 1  # передача — только от «взять»

    async def test_the_journal_says_who_refused(
        self,
        client: AsyncClient,
        token: str,
        session: AsyncSession,
        queue: FakeQueue,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        reply = await _refusal(session, monkeypatch)

        await client.post(f"/api/replies/{reply.id}/lead/refuse", headers=bearer(token))

        rows = (
            await session.scalars(
                select(AuditLogModel).where(AuditLogModel.action == AuditAction.LEAD_REFUSED)
            )
        ).all()
        assert [(row.target, (row.details or {}).get("действие")) for row in rows] == [
            (f"reply:{reply.id}", "лид — в отказ")
        ]


def park(reply: ReplyModel, decision: ReplyDecision) -> None:
    """Решение модели прямо в базе: тест о кнопках, а парковку ставит проход вида ответа
    (`lead_park.park`, `test_lead_park_pass.py`)."""
    reply.reviewed_by, reply.reviewed_at, reply.decision = lead_refusal.MODEL_BY, NOW, decision


@pytest.mark.usefixtures("filled_legal", "hook")
class TestParkedLead:
    """Лид, которому пишет система (02.12.2026): человека он не ждёт, но человек решает его в любой
    момент — «Взять в работу» и «В отказ» сначала снимают нашу метку. Отказ человека — не трогают."""

    async def test_take_lifts_our_parking_and_takes_the_lead(
        self,
        client: AsyncClient,
        token: str,
        session: AsyncSession,
        queue: FakeQueue,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        reply = await _refusal(session, monkeypatch)
        park(reply, ReplyDecision.CLARIFIED)
        await session.commit()
        before = await client.get(f"/api/threads/{reply.thread_id}", headers=bearer(token))
        assert before.json()["card"]["state"] == "lead_clarified"

        taken = await client.post(f"/api/replies/{reply.id}/lead", headers=bearer(token))

        assert taken.status_code == 200, taken.text
        await session.refresh(reply)
        assert (reply.reviewed_by, reply.decision) == ("анна@site-sample.com", None)
        assert len(queue.kwargs) == 1  # взятый человеком — в CRM, как любой взятый
        after = await client.get(f"/api/threads/{reply.thread_id}", headers=bearer(token))
        assert after.json()["card"]["state"] == "lead_taken"

    async def test_refuse_lifts_our_parking_and_refuses_the_lead(
        self,
        client: AsyncClient,
        token: str,
        session: AsyncSession,
        queue: FakeQueue,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        reply = await _refusal(session, monkeypatch)
        park(reply, ReplyDecision.TIMER)
        await session.commit()

        refused = await client.post(f"/api/replies/{reply.id}/lead/refuse", headers=bearer(token))

        assert refused.status_code == 200, refused.text
        await session.refresh(reply)
        assert (reply.reviewed_by, reply.decision) == (
            "анна@site-sample.com",
            ReplyDecision.REFUSED,
        )
        assert queue.kwargs == []
        after = await client.get(f"/api/threads/{reply.thread_id}", headers=bearer(token))
        assert after.json()["card"]["state"] == "lead_refused"

    async def test_deciding_a_newer_answer_lifts_the_earlier_parking(
        self,
        client: AsyncClient,
        token: str,
        session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Пока парковку не снял её проход, пришёл новый ответ — его и решает человек: метка
        снимается со всего диалога, и ранний ответ получает решение человека."""
        first, last = await _two_answers(session, monkeypatch)
        park(first, ReplyDecision.TIMER)
        await session.commit()
        first_id, last_id = first.id, last.id

        refused = await client.post(f"/api/replies/{last_id}/lead/refuse", headers=bearer(token))

        assert refused.status_code == 200, refused.text
        session.expire_all()
        earlier = await session.get(ReplyModel, first_id)
        assert earlier is not None
        assert (earlier.reviewed_by, earlier.decision) == (
            "анна@site-sample.com",
            ReplyDecision.REFUSED,
        )

    async def test_refuse_leaves_a_model_refusal_as_it_was(
        self,
        client: AsyncClient,
        token: str,
        session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """«В отказ» снимает только парковку: лид в отказе модели — и так в отказе."""
        reply = await _refusal(session, monkeypatch)
        park(reply, ReplyDecision.REFUSED)
        await session.commit()

        again = await client.post(f"/api/replies/{reply.id}/lead/refuse", headers=bearer(token))

        assert again.status_code == 409
        assert "уже в отказе: отказал модель" in again.json()["detail"]
        await session.refresh(reply)
        assert (reply.reviewed_by, reply.decision) == (lead_refusal.MODEL_BY, ReplyDecision.REFUSED)

    async def test_a_human_refusal_in_the_dialog_is_not_lifted(
        self,
        client: AsyncClient,
        token: str,
        session: AsyncSession,
        queue: FakeQueue,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Снимаются метки модели, и только они: отказ человека по раннему ответу стоит."""
        first, last = await _two_answers(session, monkeypatch)
        first.reviewed_by, first.reviewed_at = "борис@site-sample.com", NOW
        first.decision = ReplyDecision.REFUSED
        park(last, ReplyDecision.CLARIFIED)
        await session.commit()
        first_id, last_id = first.id, last.id

        taken = await client.post(f"/api/replies/{last_id}/lead", headers=bearer(token))

        assert taken.status_code == 200, taken.text
        session.expire_all()
        earlier = await session.get(ReplyModel, first_id)
        assert earlier is not None
        assert (earlier.reviewed_by, earlier.decision) == (
            "борис@site-sample.com",
            ReplyDecision.REFUSED,
        )

    async def test_the_repository_names_our_parking(
        self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Без снятия метки «взять» — отказ словами парковки, а не «в работе: взял модель»."""
        reply = await _refusal(session, monkeypatch)
        park(reply, ReplyDecision.TIMER)
        await session.commit()

        with pytest.raises(LeadError, match="уже на таймере: решила модель"):
            await ReplyRepository(session).take_lead(reply, by="анна@site-sample.com")


async def test_donor_answer_is_not_refused(
    client: AsyncClient,
    token: str,
    session: AsyncSession,
    sent: Any,
    inbound_secret: None,
) -> None:
    got = await Inbox(session, now=NOW).accept(reply_from(sent, "Our price is $90."))
    await session.commit()
    assert got.reply_id is not None

    refused = await client.post(f"/api/replies/{got.reply_id}/lead/refuse", headers=bearer(token))

    assert refused.status_code == 409
    assert "не лид" in refused.json()["detail"]
    reply = await session.get(ReplyModel, got.reply_id)
    assert reply is not None
    assert (reply.decision, reply.reviewed_at) == (None, None)
