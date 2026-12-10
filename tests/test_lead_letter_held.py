"""Когда письмо лиду рекламодателя снимается (`letters/lead_letter_held.py`, 02.12.2026).

Лид на таймере ждёт срока, а с того же сайта ответили снова — в этой переписке, в другой переписке
рекламодателя того же домена или письмом без привязки с адреса на сайте, и с поддомена тоже: таймер
снят, напоминания нет, ответ идёт обычным путём, лид снова ждёт человека. Автоответ, отказ доставки,
переписка донора на том же домене, похожий адрес с чужого сайта и ответ, пришедший до парковки,
таймер не снимают. Решённый ответ после парковки (отказ модели, «Взять в работу») таймер снимает и
остаётся решением диалога: диалог — «в отказе» или «в работе», а не «ждёт человека». Ответ в
переписке и переадресация — тоже снимают.

Проход — тот же, что у писем (`tests/test_lead_letter_send.py`), на следующий день после ответа:
до срока таймера неделя, и строку снимает сверка ждущих, а не письмо.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import timedelta

import pytest
from backend.features.core.domain import (
    ContactSource,
    MessageStatus,
    ReplyDecision,
    ReplyKind,
    Stage,
)
from backend.features.core.models.donor import ContactModel
from backend.features.core.models.outreach import (
    CampaignModel,
    MessageModel,
    ReplyModel,
    ThreadModel,
)
from backend.features.core.models.redirect import LeadRedirectModel
from backend.features.letters.chain import ANSWER_STEP, REMINDER_STEP
from backend.features.letters.lead_letter_held import REDIRECTED
from backend.features.letters.lead_letter_send import LEADS, Passed
from backend.features.outreach.thread_state import ThreadState
from backend.features.replies import lead_redirect, lead_refusal
from backend.features.replies.lead_decision import MODEL_BY
from backend.features.replies.lead_park import Kind, State
from backend.features.replies.pipeline import Inbox
from backend.features.replies.repository import ReplyRepository
from sqlalchemy.ext.asyncio import AsyncSession
from tests.test_lead_letter_send import (
    NOW,
    PERSON,
    Lead,
    legal,
    letters,
    parked,
    run,
    state,
    take,
)
from tests.test_lead_redirect import WROTE_TO, another

__all__ = ["legal"]  # фикстура письма — отсюда её видит pytest

#: Сверка — на следующий день после ответа: до срока таймера ещё неделя.
NEXT_DAY = NOW + timedelta(days=1)
HOST = "brand.example.test"

Answer = Callable[[AsyncSession, Lead], Awaitable[None]]


async def check(session: AsyncSession) -> Passed:
    return await run(session, now=NEXT_DAY)


async def reply(
    session: AsyncSession,
    *,
    thread_id: int | None,
    sender: str,
    kind: ReplyKind = ReplyKind.HUMAN,
) -> None:
    """Ответ прямо в базе — как его записал бы приём: в переписке или без привязки."""
    session.add(ReplyModel(thread_id=thread_id, kind=kind, raw_body="Any news?", from_email=sender))
    await session.commit()


async def thread_of(session: AsyncSession, lead: Lead, stage: Stage, email: str) -> ThreadModel:
    """Ещё одна переписка с доменом рекламодателя — в рассылке этапа `stage`, с адресом `email`."""
    campaign_id = lead.first.campaign_id
    if stage is not Stage.ADVERTISERS:
        campaign = CampaignModel(name="Доноры", stage=stage)
        session.add(campaign)
        await session.flush()
        campaign_id = campaign.id
    contact = ContactModel(domain_id=lead.first.domain_id, email=email, source=ContactSource.PAGE)
    session.add(contact)
    await session.flush()
    thread = ThreadModel(
        domain_id=lead.first.domain_id, campaign_id=campaign_id, contact_id=contact.id
    )
    session.add(thread)
    await session.flush()
    return thread


async def answered_again(session: AsyncSession, lead: Lead) -> ReplyModel:
    """Лид ответил ещё раз в той же переписке — приём принял ответ."""
    got = await Inbox(session, now=NOW + timedelta(hours=12)).accept(
        another(lead.first, "Any news?", sender=WROTE_TO, message_id="<in-2@brand.test>")
    )
    await session.commit()
    newer = await session.get(ReplyModel, got.reply_id)
    assert newer is not None
    assert newer.thread_id == lead.thread
    return newer


async def in_this_thread(session: AsyncSession, lead: Lead) -> None:
    await answered_again(session, lead)


async def unsubscribed_here(session: AsyncSession, lead: Lead) -> None:
    await reply(session, thread_id=lead.thread, sender=WROTE_TO, kind=ReplyKind.UNSUBSCRIBE)


async def in_another_advertiser_thread(session: AsyncSession, lead: Lead) -> None:
    other = await thread_of(session, lead, Stage.ADVERTISERS, f"sales@{HOST}")
    await reply(session, thread_id=other.id, sender=f"sales@{HOST}")


async def unbound_from_the_site(session: AsyncSession, _lead: Lead) -> None:
    await reply(session, thread_id=None, sender=f"ceo@{HOST}")


async def unbound_from_a_subdomain(session: AsyncSession, _lead: Lead) -> None:
    await reply(session, thread_id=None, sender=f"Anna@Mail.{HOST}")


async def auto_reply_here(session: AsyncSession, lead: Lead) -> None:
    await reply(session, thread_id=lead.thread, sender=WROTE_TO, kind=ReplyKind.AUTO_REPLY)


async def bounce_here(session: AsyncSession, lead: Lead) -> None:
    await reply(
        session, thread_id=lead.thread, sender="mailer-daemon@mx.test", kind=ReplyKind.BOUNCE
    )


async def in_a_donor_thread(session: AsyncSession, lead: Lead) -> None:
    other = await thread_of(session, lead, Stage.DONORS, f"editor@{HOST}")
    await reply(session, thread_id=other.id, sender=f"editor@{HOST}")


async def unbound_from_a_look_alike(session: AsyncSession, _lead: Lead) -> None:
    await reply(session, thread_id=None, sender=f"ceo@not{HOST}")


@pytest.mark.usefixtures("legal")
@pytest.mark.parametrize(
    "answer",
    [
        in_this_thread,
        unsubscribed_here,
        in_another_advertiser_thread,
        unbound_from_the_site,
        unbound_from_a_subdomain,
    ],
)
async def test_an_answer_from_the_same_site_cancels_the_timer(
    session: AsyncSession, answer: Answer
) -> None:
    lead = await parked(session, Kind.TIMER)
    await answer(session, lead)

    passed = await check(session)

    await session.refresh(lead.row)
    assert lead.row.state == State.CANCELLED
    reason = lead.row.reason or ""
    assert reason.startswith("с того же сайта ответили ")
    assert reason.endswith(" — ответ идёт обычным путём")
    assert passed.watched == {lead.thread: reason}
    await session.refresh(lead.reply)
    assert (lead.reply.reviewed_at, lead.reply.decision) == (None, None)  # снова ждёт человека
    await run(session, now=NOW + timedelta(days=8))
    assert await letters(session, REMINDER_STEP) == []


@pytest.mark.usefixtures("legal")
@pytest.mark.parametrize(
    "answer",
    [auto_reply_here, bounce_here, in_a_donor_thread, unbound_from_a_look_alike],
)
async def test_other_mail_keeps_the_timer(session: AsyncSession, answer: Answer) -> None:
    lead = await parked(session, Kind.TIMER)
    await answer(session, lead)

    passed = await check(session)

    assert set(passed.watched.values()) <= {LEADS}  # похожий адрес сверяется, но не снимает
    await session.refresh(lead.row)
    assert lead.row.state == State.PENDING
    assert await state(session, lead.thread) is ThreadState.LEAD_TIMER


@pytest.mark.usefixtures("legal")
async def test_an_answer_before_the_parking_keeps_the_timer(session: AsyncSession) -> None:
    """Письмо с сайта, пришедшее раньше ответа, по которому лид припаркован, — не новый ответ."""
    await reply(session, thread_id=None, sender=f"ceo@{HOST}")
    lead = await parked(session, Kind.TIMER)

    passed = await check(session)

    assert passed.watched == {}
    await session.refresh(lead.row)
    assert lead.row.state == State.PENDING


@pytest.mark.usefixtures("legal")
class TestADecidedAnswerStays:
    async def test_a_model_refusal_of_the_newer_answer_keeps_the_dialog_refused(
        self, session: AsyncSession
    ) -> None:
        """Вид ответа отказал новому ответу раньше, чем проход снял таймер: снятая метка не
        оставляет диалог «ждёт человека» — ранний ответ получает тот же отказ."""
        lead = await parked(session, Kind.TIMER)
        newer = await answered_again(session, lead)
        await lead_refusal.refuse(ReplyRepository(session), newer, by=MODEL_BY, now=NEXT_DAY)
        await session.flush()
        await lead_refusal.cover_earlier(session, newer)
        await session.commit()

        await check(session)

        await session.refresh(lead.row)
        assert lead.row.state == State.CANCELLED
        await session.refresh(lead.reply)
        assert (lead.reply.reviewed_by, lead.reply.decision) == (MODEL_BY, ReplyDecision.REFUSED)
        assert await state(session, lead.thread) is ThreadState.LEAD_REFUSED

    async def test_a_person_taking_the_newer_answer_keeps_the_lead_taken(
        self, session: AsyncSession
    ) -> None:
        lead = await parked(session, Kind.TIMER)
        newer = await answered_again(session, lead)
        await take(session, newer, now=NEXT_DAY)

        await check(session)

        await session.refresh(lead.row)
        assert lead.row.state == State.CANCELLED
        await session.refresh(lead.reply)
        assert (lead.reply.reviewed_by, lead.reply.decision) == (PERSON, None)
        assert await state(session, lead.thread) is ThreadState.LEAD_TAKEN


@pytest.mark.usefixtures("legal")
class TestTheThreadIsLed:
    async def test_an_answer_in_the_thread_cancels_the_timer(self, session: AsyncSession) -> None:
        lead = await parked(session, Kind.TIMER)
        session.add(
            MessageModel(
                campaign_id=lead.first.campaign_id,
                thread_id=lead.thread,
                domain_id=lead.first.domain_id,
                step=ANSWER_STEP,
                status=MessageStatus.SENT,
                idempotency_key=f"advertisers:{HOST}:answer:{lead.reply.id}",
                answers_reply_id=lead.reply.id,
            )
        )
        await session.commit()

        await check(session)

        await session.refresh(lead.row)
        assert (lead.row.state, lead.row.reason) == (State.CANCELLED, lead_redirect.ANSWERED)

    async def test_a_redirect_in_the_thread_cancels_the_timer(self, session: AsyncSession) -> None:
        lead = await parked(session, Kind.TIMER)
        session.add(
            LeadRedirectModel(
                reply_id=lead.reply.id, thread_id=lead.thread, state=lead_redirect.State.PENDING
            )
        )
        await session.commit()

        await check(session)

        await session.refresh(lead.row)
        assert (lead.row.state, lead.row.reason) == (State.CANCELLED, REDIRECTED)
