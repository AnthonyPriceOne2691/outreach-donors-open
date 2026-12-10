"""Письма лиду рекламодателя без человека: проход строк `lead_letters` (`letters/lead_letter_send.py`,
02.12.2026).

Строки заводит сам тест: ответ рекламодателя принимает приём, тест паркует его так, как паркует
проход вида ответа (метка модели и строка, `lead_park.park`; сам запуск — `test_lead_park_pass.py`),
и гоняет проход по дням. Проверяется то, чего по зелёному прогону не видно: письмо ушло ответом в ту же ветку, с
ящика переписки и на адрес, с которого ответили, — в рабочие часы получателя и в лимитах ящика, а
первым письмом не посчиталось; человек, стоп-лист, отказ доставки и рубильник письмо снимают, и лид
снова ждёт человека; таймер — напоминание через неделю и «не ответил» ещё через неделю; на повторе
прохода письмо одно.

Почта — нулевая с записью: к провайдерам тест не ходит.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

import pytest
from backend.config import lead_letters as lead_letters_cfg
from backend.config import outreach as outreach_cfg
from backend.features.core.domain import MessageStatus, Stage, SuppressionReason
from backend.features.core.models.lead_letter import LeadLetterModel
from backend.features.core.models.ops import SuppressionModel
from backend.features.core.models.outreach import MessageModel, ReplyModel, SenderModel
from backend.features.letters import autosend, lead_letter_send, recipient_dns, thread_send
from backend.features.letters.chain import CLARIFY_STEP, REMINDER_STEP
from backend.features.letters.lead_letter_send import (
    BOUNCED,
    EXPIRED,
    RETRY_AFTER,
    SWITCHED_OFF,
    Passed,
)
from backend.features.outreach.repository import OutreachRepository
from backend.features.outreach.thread_state import ThreadState
from backend.features.outreach.threads import state_of
from backend.features.replies import lead_refusal
from backend.features.replies.lead_decision import MODEL_BY
from backend.features.replies.lead_park import DECISIONS, Kind, State
from backend.features.replies.pipeline import Inbox
from backend.features.replies.repository import ReplyRepository
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from tests.test_lead_redirect import NEXT_MONDAY, SATURDAY, WROTE_TO, Recording, another
from tests.test_letters_advertisers import NOW, SECRET, sent_offer

#: Оффер ушёл и рекламодатель ответил в NOW (понедельник, день): через час пауза ящика после первого
#: письма кончилась, окно получателя открыто.
LATER = NOW + timedelta(hours=1)
#: Срок таймера и ожидание после напоминания — по неделе: понедельник, день.
TIMER = timedelta(days=7)
WAIT = timedelta(days=7)

#: Ящик переписки, `Message-ID` ответа лида и его ответы: прайс у себя и «передали команде».
BOX = "max@offers.test"
INBOUND = "<in-1@brand.test>"
THEIR_PRICE = "Hello, a sponsored article on our blog is $350, the link is included."
LATER_TEXT = "Thanks for the note. I've forwarded it to my colleagues in marketing to consider."
#: Кто из наших взял лид в работу.
PERSON = "anna@ours.example.test"


@pytest.fixture
def legal(filled_legal: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """Письмо можно отправить, метка ответа подписана секретом приёма; оба рубильника включены,
    сроки — по неделе, что бы ни стояло в окружении."""
    monkeypatch.setattr(outreach_cfg, "INBOUND_SECRET", SECRET)
    monkeypatch.setattr(lead_letters_cfg, "CLARIFY_ENABLED", True)
    monkeypatch.setattr(lead_letters_cfg, "REMINDER_ENABLED", True)
    monkeypatch.setattr(lead_letters_cfg, "REMINDER_WAIT_DAYS", WAIT.days)


@dataclass(frozen=True, slots=True)
class Lead:
    """Лид, которому пишет система: первое письмо переписки, ответ, по которому лид припаркован, и
    строка письма."""

    first: MessageModel
    reply: ReplyModel
    row: LeadLetterModel

    @property
    def thread(self) -> int:
        assert self.reply.thread_id is not None
        return self.reply.thread_id


async def parked(session: AsyncSession, kind: Kind, *, sender: str = WROTE_TO) -> Lead:
    """Оффер ушёл в NOW, рекламодатель ответил с адреса `sender`, и лид припаркован видом `kind`:
    метка модели на ответе и строка со сроком — уточнение сразу, таймер через неделю."""
    first = await sent_offer(session)
    text = THEIR_PRICE if kind is Kind.CLARIFY else LATER_TEXT
    got = await Inbox(session, now=NOW).accept(
        another(first, text, sender=sender, message_id=INBOUND)
    )
    await session.commit()
    reply = await session.get(ReplyModel, got.reply_id)
    assert reply is not None
    assert reply.thread_id is not None
    reply.reviewed_by, reply.reviewed_at, reply.decision = MODEL_BY, NOW, DECISIONS[kind]
    due = NOW if kind is Kind.CLARIFY else NOW + TIMER
    row = LeadLetterModel(reply_id=reply.id, thread_id=reply.thread_id, kind=kind, due_at=due)
    session.add(row)
    await session.commit()
    return Lead(first, reply, row)


async def run(
    session: AsyncSession, *, now: datetime, transport: Recording | None = None
) -> Passed:
    """Один проход в минуту `now`."""
    mail = transport or Recording()
    return await lead_letter_send.run(session, mail, now=now, limit=lead_letters_cfg.BATCH)


async def letters(session: AsyncSession, step: int) -> list[MessageModel]:
    found = await session.scalars(
        select(MessageModel).where(MessageModel.step == step).order_by(MessageModel.id)
    )
    return list(found.all())


async def state(session: AsyncSession, thread_id: int) -> ThreadState:
    """Состояние диалога, как его считают экраны, — по свежим ответам из базы."""
    replies = await session.scalars(
        select(ReplyModel)
        .where(ReplyModel.thread_id == thread_id)
        .execution_options(populate_existing=True)
    )
    statuses = await session.scalars(
        select(MessageModel.status).where(MessageModel.thread_id == thread_id)
    )
    return state_of(set(statuses.all()), replies.all(), Stage.ADVERTISERS)


async def take(session: AsyncSession, reply: ReplyModel, *, now: datetime) -> None:
    """«Взять в работу» — как маршрут: метки модели снимаются, лид взят, ранние ждущие — тоже."""
    await lead_refusal.lift_model_marks(session, reply, refusal=True)
    await ReplyRepository(session).take_lead(reply, by=PERSON, now=now)
    await session.flush()
    await lead_refusal.cover_earlier(session, reply)
    await session.commit()


@pytest.mark.usefixtures("legal")
class TestTheLetterGoes:
    async def test_the_clarification_goes_as_a_reply_in_the_thread(
        self, session: AsyncSession
    ) -> None:
        lead = await parked(session, Kind.CLARIFY)
        transport = Recording()

        passed = await run(session, now=LATER, transport=transport)

        [letter] = await letters(session, CLARIFY_STEP)
        assert letter.status is MessageStatus.SENT
        assert (letter.thread_id, letter.sender_id) == (lead.thread, lead.first.sender_id)
        assert letter.subject == f"Re: {lead.first.subject}"
        body = letter.body or ""
        assert body.startswith("Hi,\n\nThank you for your reply.")
        assert "Best regards,\nAnna Ro\n1 Main Street, Dublin" in body
        assert letter.idempotency_key == f"advertisers:brand.example.test:clarify:{lead.thread}"
        assert letter.answers_reply_id == lead.reply.id
        assert letter.next_action_at is None  # добивок после него нет
        [out] = transport.seen
        assert (out.to, out.from_email, out.in_reply_to) == (WROTE_TO, BOX, INBOUND)
        await session.refresh(lead.row)
        assert (lead.row.state, lead.row.message_id, lead.row.decided_at) == (
            State.SENT,
            letter.id,
            LATER,
        )
        assert passed.delivered == {lead.thread: thread_send.SENT}
        assert passed.moved == {State.LETTER: 1, State.SENT: 1}
        assert await state(session, lead.thread) is ThreadState.LEAD_CLARIFIED

    async def test_it_goes_to_the_address_that_replied(self, session: AsyncSession) -> None:
        """Ответили не с того адреса, куда ушло первое письмо, — уточнение уходит ответившему."""
        await parked(session, Kind.CLARIFY, sender="boss@brand.example.test")
        transport = Recording()

        await run(session, now=LATER, transport=transport)

        [out] = transport.seen
        assert (out.to, out.from_email, out.in_reply_to) == (
            "boss@brand.example.test",
            BOX,
            INBOUND,
        )

    async def test_a_repeated_pass_keeps_one_letter(self, session: AsyncSession) -> None:
        await parked(session, Kind.CLARIFY)
        transport = Recording()

        for moment in (SATURDAY, SATURDAY + timedelta(hours=1), NEXT_MONDAY, NEXT_MONDAY + WAIT):
            await run(session, now=moment, transport=transport)

        assert len(await letters(session, CLARIFY_STEP)) == 1
        assert len(transport.seen) == 1


@pytest.mark.usefixtures("legal")
class TestTheLetterWaits:
    async def test_out_of_hours_it_waits_for_the_recipients_working_day(
        self, session: AsyncSession
    ) -> None:
        lead = await parked(session, Kind.CLARIFY)
        transport = Recording()

        await run(session, now=SATURDAY, transport=transport)

        [letter] = await letters(session, CLARIFY_STEP)
        assert letter.status is MessageStatus.QUEUED
        await session.refresh(lead.row)
        assert lead.row.state == State.LETTER
        assert (lead.row.reason or "").startswith("ждёт рабочего времени получателей")
        assert transport.seen == []

        await run(session, now=NEXT_MONDAY, transport=transport)

        await session.refresh(letter)
        assert letter.status is MessageStatus.SENT
        assert [out.in_reply_to for out in transport.seen] == [INBOUND]

    async def test_a_box_resting_after_its_first_letter_holds_it(
        self, session: AsyncSession
    ) -> None:
        """Пауза ящика между первыми письмами держит и письмо лиду, а само оно первым письмом не
        считается: ни в дневном счёте ящика, ни в его паузе."""
        lead = await parked(session, Kind.CLARIFY)
        transport = Recording()

        await run(session, now=NOW + timedelta(minutes=1), transport=transport)

        await session.refresh(lead.row)
        assert lead.row.state == State.LETTER
        assert "отдыхает между первыми письмами" in (lead.row.reason or "")
        assert transport.seen == []

        await run(session, now=LATER, transport=transport)

        assert len(transport.seen) == 1
        box = lead.first.sender_id
        assert box is not None
        first_only = await OutreachRepository(session).sent_today(now=LATER, first_only=True)
        assert first_only == {box: 1}
        rests = await autosend.rests(session, Stage.ADVERTISERS, LATER + timedelta(minutes=1))
        assert box not in rests

    async def test_a_spent_daily_limit_holds_it(self, session: AsyncSession) -> None:
        lead = await parked(session, Kind.CLARIFY)
        box = await session.get(SenderModel, lead.first.sender_id)
        assert box is not None
        box.daily_cap = 1  # его выбрало первое письмо
        await session.commit()
        transport = Recording()

        await run(session, now=LATER, transport=transport)

        await session.refresh(lead.row)
        assert lead.row.state == State.LETTER
        assert (lead.row.reason or "").startswith("1 ящик выбрал дневной лимит")
        assert transport.seen == []

    async def test_a_silent_dns_of_the_recipient_holds_it(
        self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Своего DNS отправка у писем переписки не спрашивает — его спрашивает общий путь до неё."""
        lead = await parked(session, Kind.CLARIFY)

        async def silent(_email: str, *, now: datetime) -> bool:
            return now == LATER

        monkeypatch.setattr(recipient_dns, "holds", silent)
        transport = Recording()

        await run(session, now=LATER, transport=transport)

        await session.refresh(lead.row)
        assert lead.row.state == State.LETTER
        assert lead.row.reason == "DNS домена brand.example.test не отвечает — письмо ждёт"
        assert transport.seen == []

        await run(session, now=LATER + timedelta(minutes=10), transport=transport)

        assert len(transport.seen) == 1

    async def test_an_unset_signature_waits_and_the_row_tries_again_after_its_pause(
        self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Подпись не задана — письма нет и в очереди: строка ждёт свою паузу, а не каждый проход."""
        lead = await parked(session, Kind.CLARIFY)
        monkeypatch.setattr(outreach_cfg, "SENDER_NAME", "")

        await run(session, now=LATER)

        await session.refresh(lead.row)
        assert (lead.row.state, lead.row.message_id, lead.row.tried_at) == (
            State.PENDING,
            None,
            LATER,
        )
        assert "не задано имя отправителя" in (lead.row.reason or "")
        monkeypatch.setattr(outreach_cfg, "SENDER_NAME", "Anna Ro")
        transport = Recording()

        await run(session, now=LATER + RETRY_AFTER / 2, transport=transport)

        assert await letters(session, CLARIFY_STEP) == []

        await run(session, now=LATER + RETRY_AFTER, transport=transport)

        assert len(transport.seen) == 1


@pytest.mark.usefixtures("legal")
class TestTheLetterStops:
    async def test_without_the_box_of_the_thread_there_is_no_letter(
        self, session: AsyncSession
    ) -> None:
        """Ящик, начавший переписку, удалили: с другого письмо ушло бы незнакомцем — его нет, и лид
        снова ждёт человека."""
        lead = await parked(session, Kind.CLARIFY)
        box = await session.get(SenderModel, lead.first.sender_id)
        await session.delete(box)
        await session.commit()

        await run(session, now=LATER)

        await session.refresh(lead.row)
        assert lead.row.state == State.STOPPED
        assert "нет ящика, с которого ушло первое письмо" in (lead.row.reason or "")
        assert await letters(session, CLARIFY_STEP) == []
        assert await state(session, lead.thread) is ThreadState.LEAD

    async def test_a_lead_taken_by_a_person_stops_it_and_keeps_the_decision(
        self, session: AsyncSession
    ) -> None:
        lead = await parked(session, Kind.CLARIFY)
        transport = Recording()
        await run(session, now=SATURDAY, transport=transport)  # письмо ждёт понедельника
        await take(session, lead.reply, now=SATURDAY)

        passed = await run(session, now=NEXT_MONDAY, transport=transport)

        [letter] = await letters(session, CLARIFY_STEP)
        assert letter.status is MessageStatus.STOPPED
        said = f"лид уже в работе: взял {PERSON} 26.09.2026"
        assert (letter.failure_reason or "").startswith(said)
        await session.refresh(lead.row)
        assert lead.row.state == State.CANCELLED
        assert (lead.row.reason or "").startswith(said)
        assert passed.watched == {lead.thread: lead.row.reason}
        await session.refresh(lead.reply)
        assert (lead.reply.reviewed_by, lead.reply.decision) == (PERSON, None)
        assert await state(session, lead.thread) is ThreadState.LEAD_TAKEN
        assert transport.seen == []

    async def test_the_stoplist_stops_it_and_the_lead_waits_for_a_person(
        self, session: AsyncSession
    ) -> None:
        lead = await parked(session, Kind.CLARIFY)
        session.add(SuppressionModel(email=WROTE_TO, reason=SuppressionReason.MANUAL))
        await session.commit()
        transport = Recording()

        await run(session, now=LATER, transport=transport)

        [letter] = await letters(session, CLARIFY_STEP)
        assert letter.status is MessageStatus.STOPPED
        await session.refresh(lead.row)
        assert lead.row.state == State.STOPPED
        reason = lead.row.reason or ""
        assert reason.startswith("письмо не ушло: ")
        assert "стоп-лист" in reason
        await session.refresh(lead.reply)
        assert (lead.reply.reviewed_at, lead.reply.decision) == (None, None)
        assert await state(session, lead.thread) is ThreadState.LEAD
        assert transport.seen == []

    async def test_a_bounce_after_sending_stops_it(self, session: AsyncSession) -> None:
        """Уточнение ушло, а отказ доставки пришёл потом: лида письмо не дошло — он снова ждёт
        человека."""
        lead = await parked(session, Kind.CLARIFY)
        await run(session, now=LATER)
        [letter] = await letters(session, CLARIFY_STEP)
        letter.status = MessageStatus.BOUNCED
        await session.commit()

        passed = await run(session, now=LATER + timedelta(minutes=30))

        await session.refresh(lead.row)
        assert (lead.row.state, lead.row.reason) == (State.STOPPED, BOUNCED)
        assert passed.bounced == {lead.thread: BOUNCED}
        assert await state(session, lead.thread) is ThreadState.LEAD


@pytest.mark.usefixtures("legal")
class TestTheSwitch:
    async def test_a_switched_off_kind_releases_its_rows_and_their_letters(
        self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        lead = await parked(session, Kind.CLARIFY)
        await run(session, now=SATURDAY)  # письмо заведено и ждёт понедельника
        monkeypatch.setattr(lead_letters_cfg, "CLARIFY_ENABLED", False)
        transport = Recording()

        passed = await run(session, now=NEXT_MONDAY, transport=transport)

        assert passed.switched_off == {lead.thread: SWITCHED_OFF}
        [letter] = await letters(session, CLARIFY_STEP)
        assert (letter.status, letter.failure_reason) == (MessageStatus.STOPPED, SWITCHED_OFF)
        await session.refresh(lead.row)
        assert (lead.row.state, lead.row.reason) == (State.CANCELLED, SWITCHED_OFF)
        assert await state(session, lead.thread) is ThreadState.LEAD
        assert transport.seen == []

    async def test_a_sent_clarification_stays_as_it_went(
        self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Ушедшее уточнение строку кончило: рубильник, выключенный после, его не снимает, и лид
        ждёт ответа на него, а не человека."""
        lead = await parked(session, Kind.CLARIFY)
        await run(session, now=LATER)
        monkeypatch.setattr(lead_letters_cfg, "CLARIFY_ENABLED", False)

        passed = await run(session, now=LATER + timedelta(hours=1))

        assert passed.switched_off == {}
        await session.refresh(lead.row)
        assert lead.row.state == State.SENT
        assert await state(session, lead.thread) is ThreadState.LEAD_CLARIFIED

    async def test_a_sent_clarification_that_bounced_is_released_with_its_switch_off(
        self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Уточнение ушло, его рубильник выключили, а отказ доставки пришёл потом: строку снимает и
        выключенный вид — лид снова ждёт человека, а не висит «уточнили предложение»."""
        lead = await parked(session, Kind.CLARIFY)
        await run(session, now=LATER)
        [letter] = await letters(session, CLARIFY_STEP)
        letter.status = MessageStatus.BOUNCED
        await session.commit()
        monkeypatch.setattr(lead_letters_cfg, "CLARIFY_ENABLED", False)

        passed = await run(session, now=LATER + timedelta(hours=1))

        assert passed.bounced == {lead.thread: BOUNCED}
        await session.refresh(lead.row)
        assert (lead.row.state, lead.row.reason) == (State.STOPPED, BOUNCED)
        assert await state(session, lead.thread) is ThreadState.LEAD

    async def test_with_both_switches_off_release_stops_the_letter_without_mail(
        self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Выключены оба рубильника — проход только снимает (`release_off`): письмо в очереди
        снято записью, почты у такого прохода нет вовсе."""
        lead = await parked(session, Kind.CLARIFY)
        await run(session, now=SATURDAY)  # письмо заведено и ждёт понедельника
        monkeypatch.setattr(lead_letters_cfg, "CLARIFY_ENABLED", False)
        monkeypatch.setattr(lead_letters_cfg, "REMINDER_ENABLED", False)

        passed = await lead_letter_send.release_off(
            session, now=NEXT_MONDAY, limit=lead_letters_cfg.BATCH
        )

        assert passed.switched_off == {lead.thread: SWITCHED_OFF}
        assert passed.moved == {State.CANCELLED: 1}
        [letter] = await letters(session, CLARIFY_STEP)
        assert (letter.status, letter.failure_reason) == (MessageStatus.STOPPED, SWITCHED_OFF)
        await session.refresh(lead.row)
        assert (lead.row.state, lead.row.decided_at) == (State.CANCELLED, NEXT_MONDAY)
        assert await state(session, lead.thread) is ThreadState.LEAD


@pytest.mark.usefixtures("legal")
class TestTheTimer:
    async def test_a_week_then_a_reminder_then_a_week_and_the_lead_waits_for_a_person(
        self, session: AsyncSession
    ) -> None:
        lead = await parked(session, Kind.TIMER)
        transport = Recording()

        await run(session, now=NOW + TIMER - timedelta(hours=1), transport=transport)

        assert await letters(session, REMINDER_STEP) == []
        assert await state(session, lead.thread) is ThreadState.LEAD_TIMER

        await run(session, now=NOW + TIMER, transport=transport)

        [reminder] = await letters(session, REMINDER_STEP)
        assert reminder.status is MessageStatus.SENT
        assert reminder.subject == f"Re: {lead.first.subject}"
        assert "Last week you let me know" in (reminder.body or "")
        assert reminder.idempotency_key == (
            f"advertisers:brand.example.test:reminder:{lead.thread}"
        )
        [out] = transport.seen
        assert (out.to, out.from_email, out.in_reply_to) == (WROTE_TO, BOX, INBOUND)
        await session.refresh(lead.row)
        assert (lead.row.state, lead.row.due_at, lead.row.decided_at) == (
            State.SENT,
            NOW + TIMER + WAIT,
            None,
        )
        assert await state(session, lead.thread) is ThreadState.LEAD_TIMER

        await run(session, now=NOW + TIMER + WAIT - timedelta(hours=1), transport=transport)

        await session.refresh(lead.row)
        assert lead.row.state == State.SENT

        passed = await run(session, now=NOW + TIMER + WAIT, transport=transport)

        await session.refresh(lead.row)
        expired = EXPIRED.format(days=WAIT.days)
        assert (lead.row.state, lead.row.reason) == (State.EXPIRED, expired)
        assert lead.row.decided_at == NOW + TIMER + WAIT
        assert passed.expired == {lead.thread: expired}
        await session.refresh(lead.reply)
        assert (lead.reply.reviewed_at, lead.reply.decision) == (None, None)
        assert await state(session, lead.thread) is ThreadState.LEAD

        await run(session, now=NOW + TIMER + WAIT + TIMER, transport=transport)

        assert len(await letters(session, REMINDER_STEP)) == 1  # второго напоминания нет
        assert len(transport.seen) == 1
