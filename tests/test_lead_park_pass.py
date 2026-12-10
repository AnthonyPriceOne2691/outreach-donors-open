"""Письма лиду без человека — запуск в проходе вида ответа (`reply_kind_pass._park`, `lead_park.park`,
02.12.2026).

Ответ рекламодателя принимает приём, вид называет подставная модель, проход вида ответа паркует лид:
строка `lead_letters` и метка модели — тем же коммитом, что снимок. Проверяется каждое условие: оба
вида паркуют; повтор прохода строку не удваивает; выключенный рубильник, закрытый текст, неуверенный
вид и старый ответ — не паркуют, ответ ждёт человека; ответ не последний с сайта, решение в диалоге и
ранний ждущий ответ — тоже, и ранний ответ не прячется; после уточнения — ничего (отказ — в отказ), после
таймера уточнение можно, второго таймера нет. И сквозной путь: припаркован — проход строк отправил
письмо; ответ с сайта снял таймер, и лид снова ждёт человека.

Почта — нулевая с записью, модель — подставная: к провайдерам тест не ходит.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import datetime, timedelta

import pytest
from backend.config import lead_letters as lead_letters_cfg
from backend.config import outreach as outreach_cfg
from backend.features.core.domain import MessageStatus, ReplyDecision
from backend.features.core.models.lead_letter import LeadLetterModel
from backend.features.core.models.outreach import MessageModel, ReplyModel
from backend.features.letters import lead_letter_texts
from backend.features.letters.chain import CLARIFY_STEP
from backend.features.outreach.thread_state import ThreadState
from backend.features.replies import lead_park, reply_kind_pass
from backend.features.replies.lead_decision import MODEL_BY
from backend.features.replies.lead_park import Kind, State
from backend.features.replies.pipeline import Inbox
from backend.features.replies.repository import LeadError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from tests.test_advertiser_reply import Model
from tests.test_lead_handoff import hook
from tests.test_lead_letter_send import LATER, LATER_TEXT, THEIR_PRICE, letters, state
from tests.test_lead_letter_send import run as letters_pass
from tests.test_lead_redirect import WROTE_TO, Recording, another
from tests.test_letters_advertisers import NOW, SECRET, sent_offer

__all__ = ["hook"]  # фикстура — отсюда её видит pytest

#: Слова ответов, которые модель приводит дословно: их прайс, «позже», отказ.
PRICE_WORDS = "a sponsored article on our blog is $350"
LATER_WORDS = "forwarded it to my colleagues in marketing"
REFUSED_WORDS = "we are not interested in this"
REFUSAL = f"Hi, thanks, but {REFUSED_WORDS}."
QUESTION = "Who are you, exactly?"
#: Кто из наших решил лид.
PERSON = "anna@ours.example.test"


@pytest.fixture
def switched_on(filled_legal: None, hook: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """Письмо можно отправить, метка ответа подписана секретом приёма; оба рубильника включены,
    сроки — по умолчанию, что бы ни стояло в окружении."""
    monkeypatch.setattr(outreach_cfg, "INBOUND_SECRET", SECRET)
    monkeypatch.setattr(lead_letters_cfg, "CLARIFY_ENABLED", True)
    monkeypatch.setattr(lead_letters_cfg, "REMINDER_ENABLED", True)
    monkeypatch.setattr(lead_letters_cfg, "TIMER_DAYS", lead_letters_cfg.DEFAULT_TIMER_DAYS)
    monkeypatch.setattr(lead_letters_cfg, "FRESH_HOURS", lead_letters_cfg.DEFAULT_FRESH_HOURS)


def kinds(*, confidence: float = 0.95, quote: str | None = None) -> Callable[[str], str]:
    """Модель по тексту ответа: их прайс, «позже», отказ — по своим словам, иначе «другое»."""

    def answer(user: str) -> str:
        known = ((PRICE_WORDS, "their_price"), (LATER_WORDS, "later"), (REFUSED_WORDS, "refusal"))
        for words, kind in known:
            if words in user:
                said = quote or words
                return json.dumps({"kind": kind, "quote": said, "confidence": confidence})
        return json.dumps({"kind": "other", "quote": QUESTION, "confidence": 0.95})

    return answer


def inbound(number: int) -> str:
    """`Message-ID` ответа номер `number`."""
    return f"<in-{number}@brand.example.test>"


async def answered(
    session: AsyncSession, text: str, *, first: MessageModel | None = None, at: datetime = NOW
) -> ReplyModel:
    """Рекламодатель ответил текстом `text` в минуту `at` — на оффер `first` или на новый, ушедший
    в NOW. Номер письма ответа — по числу ответов (`inbound`). Время ответа — `at`: база
    ставит своё, по часам, а свежесть и «новее с сайта» считаются по нему."""
    letter = first or await sent_offer(session)
    number = len((await session.scalars(select(ReplyModel.id))).all()) + 1
    incoming = another(letter, text, sender=WROTE_TO, message_id=inbound(number))
    got = await Inbox(session, now=at).accept(incoming)
    await session.commit()
    reply = await session.get(ReplyModel, got.reply_id)
    assert reply is not None
    assert reply.thread_id is not None
    reply.created_at = at
    await session.commit()
    return reply


async def first_of(session: AsyncSession, reply: ReplyModel) -> MessageModel:
    """Оффер переписки ответа — чтобы ответить в неё ещё раз."""
    found = await session.scalar(
        select(MessageModel).where(MessageModel.thread_id == reply.thread_id).limit(1)
    )
    assert found is not None
    return found


async def kind_pass(
    session: AsyncSession, *, now: datetime = NOW, model: Model | None = None
) -> reply_kind_pass.Passed:
    """Один проход вида ответа в минуту `now`."""
    reader = model or Model(kinds())
    return await reply_kind_pass.run(session, reader.client(), now=now, limit=20)


async def rows(session: AsyncSession) -> list[LeadLetterModel]:
    found = await session.scalars(
        select(LeadLetterModel)
        .order_by(LeadLetterModel.id)
        .execution_options(populate_existing=True)
    )
    return list(found.all())


async def fresh(session: AsyncSession, reply: ReplyModel) -> ReplyModel:
    await session.refresh(reply)
    return reply


def held_of(reply: ReplyModel) -> tuple[str | None, str | None]:
    """Что снимок говорит о письме: вид письма и почему не припаркован."""
    assert reply.model_parse is not None
    return reply.model_parse["letter"], reply.model_parse["letter_held"]


async def waits(session: AsyncSession, reply: ReplyModel, why: str) -> None:
    """Лид не припаркован: строки нет, ответ ждёт человека, а снимок говорит почему."""
    assert await rows(session) == []
    reply = await fresh(session, reply)
    assert (reply.reviewed_by, reply.reviewed_at, reply.decision) == (None, None, None)
    assert held_of(reply) == (None, why)


@pytest.mark.usefixtures("switched_on")
class TestTheLeadIsParked:
    async def test_their_price_parks_a_clarification_due_now(self, session: AsyncSession) -> None:
        reply = await answered(session, THEIR_PRICE)

        passed = await kind_pass(session)

        assert (passed.read, passed.parked, passed.refused, passed.held) == (1, 1, 0, 0)
        [row] = await rows(session)
        assert (row.kind, row.state, row.reply_id, row.thread_id, row.due_at) == (
            Kind.CLARIFY,
            State.PENDING,
            reply.id,
            reply.thread_id,
            NOW,
        )
        reply = await fresh(session, reply)
        assert (reply.reviewed_by, reply.reviewed_at, reply.decision) == (
            MODEL_BY,
            NOW,
            ReplyDecision.CLARIFIED,
        )
        assert held_of(reply) == ("clarify", None)
        assert reply.model_parse is not None
        assert reply.model_parse["kind"] == "their_price"
        assert reply.thread_id is not None
        assert await state(session, reply.thread_id) is ThreadState.LEAD_CLARIFIED

    async def test_later_parks_a_timer_due_a_week_after_the_answer(
        self, session: AsyncSession
    ) -> None:
        """Срок таймера — от ответа, а не от прохода: модель могла прочесть его через час."""
        reply = await answered(session, LATER_TEXT)

        passed = await kind_pass(session, now=NOW + timedelta(hours=1))

        assert passed.parked == 1
        [row] = await rows(session)
        assert (row.kind, row.state, row.due_at) == (
            Kind.TIMER,
            State.PENDING,
            NOW + timedelta(days=7),
        )
        reply = await fresh(session, reply)
        assert (reply.reviewed_by, reply.decision) == (MODEL_BY, ReplyDecision.TIMER)
        assert held_of(reply) == ("timer", None)
        assert reply.thread_id is not None
        assert await state(session, reply.thread_id) is ThreadState.LEAD_TIMER

    async def test_a_repeated_pass_keeps_one_row(self, session: AsyncSession) -> None:
        await answered(session, THEIR_PRICE)
        model = Model(kinds())

        await kind_pass(session, model=model)
        again = await kind_pass(session, model=model)

        assert len(await rows(session)) == 1
        assert len(model.seen) == 1
        assert (again.read, again.parked) == (0, 0)

    async def test_a_fresh_answer_on_the_edge_is_parked(self, session: AsyncSession) -> None:
        await answered(session, THEIR_PRICE)

        passed = await kind_pass(session, now=NOW + timedelta(hours=47))

        assert passed.parked == 1


@pytest.mark.usefixtures("switched_on")
class TestTheLeadWaitsForAHuman:
    @pytest.mark.parametrize(
        ("text", "switch"),
        [(THEIR_PRICE, "CLARIFY_ENABLED"), (LATER_TEXT, "REMINDER_ENABLED")],
    )
    async def test_a_switched_off_letter_parks_nothing(
        self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, text: str, switch: str
    ) -> None:
        monkeypatch.setattr(lead_letters_cfg, switch, False)
        reply = await answered(session, text)

        passed = await kind_pass(session)

        assert (passed.read, passed.parked) == (1, 0)
        await waits(session, reply, reply_kind_pass.SWITCHED_OFF)

    @pytest.mark.parametrize(
        ("text", "letter"), [(THEIR_PRICE, "clarify"), (LATER_TEXT, "reminder")]
    )
    async def test_a_text_not_approved_parks_nothing(
        self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, text: str, letter: str
    ) -> None:
        monkeypatch.setitem(lead_letter_texts.APPROVED, letter, False)
        reply = await answered(session, text)

        await kind_pass(session)

        await waits(session, reply, reply_kind_pass.NOT_APPROVED)

    @pytest.mark.parametrize(
        ("confidence", "quote"),
        [(0.89, None), (0.95, "we quote a price for a sponsored article")],
        ids=["not-confident", "no-verbatim-words"],
    )
    async def test_an_unsure_kind_parks_nothing(
        self, session: AsyncSession, confidence: float, quote: str | None
    ) -> None:
        reply = await answered(session, THEIR_PRICE)

        await kind_pass(session, model=Model(kinds(confidence=confidence, quote=quote)))

        await waits(session, reply, reply_kind_pass.UNSURE)

    async def test_an_old_answer_is_not_parked_by_the_pass(self, session: AsyncSession) -> None:
        """Хвост лидов, ждавших человека до включения, писем без человека сам не получает."""
        reply = await answered(session, LATER_TEXT)

        await kind_pass(session, now=NOW + timedelta(hours=49))

        await waits(session, reply, reply_kind_pass.STALE.format(hours=48))

    async def test_an_answer_that_is_not_the_last_from_the_site_is_not_parked(
        self, session: AsyncSession
    ) -> None:
        first = await answered(session, THEIR_PRICE)
        later = await answered(
            session, QUESTION, first=await first_of(session, first), at=NOW + timedelta(hours=1)
        )

        passed = await kind_pass(session, now=NOW + timedelta(hours=1))

        assert (passed.read, passed.parked) == (2, 0)
        assert await rows(session) == []
        first, later = await fresh(session, first), await fresh(session, later)
        letter, why = held_of(first)
        assert letter is None
        assert why is not None
        assert why.startswith("с того же сайта ответили")
        assert (first.reviewed_at, later.reviewed_at) == (None, None)

    @pytest.mark.parametrize("text", [THEIR_PRICE, LATER_TEXT])
    async def test_an_earlier_waiting_answer_keeps_the_dialog_with_a_human(
        self, session: AsyncSession, text: str
    ) -> None:
        """Вопрос, заданный до прайса или «позже», письмо системы не прячет: парковки нет, оба
        ответа ждут человека (03.12.2026)."""
        first = await answered(session, QUESTION)
        last = await answered(
            session, text, first=await first_of(session, first), at=NOW + timedelta(hours=1)
        )

        passed = await kind_pass(session, now=NOW + timedelta(hours=1))

        assert (passed.read, passed.parked) == (2, 0)
        await waits(session, last, reply_kind_pass.EARLIER)
        first = await fresh(session, first)
        assert (first.reviewed_by, first.reviewed_at, first.decision) == (None, None, None)
        assert held_of(first) == (None, None)  # «другое» к письму не ведёт

    async def test_a_lead_a_human_decided_is_not_parked(self, session: AsyncSession) -> None:
        first = await answered(session, QUESTION)
        first.reviewed_by, first.reviewed_at = PERSON, NOW
        await session.commit()
        reply = await answered(
            session, THEIR_PRICE, first=await first_of(session, first), at=NOW + timedelta(hours=1)
        )

        await kind_pass(session, now=NOW + timedelta(hours=1))

        assert await rows(session) == []
        reply = await fresh(session, reply)
        assert reply.reviewed_at is None
        letter, why = held_of(reply)
        assert letter is None
        assert why is not None
        assert why.startswith(f"лид уже в работе: взял {PERSON}")

    async def test_an_answer_decided_while_the_model_read_is_not_parked(
        self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Человек решил ответ, пока модель его читала: проверка кнопок (`open_lead`) отказывает."""
        words = "Лид по ответу уже в работе"

        async def decided(_repository: object, _reply: ReplyModel) -> None:
            raise LeadError(words)

        monkeypatch.setattr(lead_park.ReplyRepository, "open_lead", decided)
        reply = await answered(session, THEIR_PRICE)

        passed = await kind_pass(session)

        assert passed.parked == 0
        await waits(session, reply, words)


async def parked_then_answered(
    session: AsyncSession, first_text: str, then: str, *, state: State
) -> tuple[ReplyModel, ReplyModel]:
    """Лид припарковали по ответу `first_text`, строка пришла в `state`, а через день с сайта
    ответили снова — текстом `then`."""
    first = await answered(session, first_text)
    await kind_pass(session)
    [row] = await rows(session)
    row.state = state
    await session.commit()
    day = NOW + timedelta(days=1)
    reply = await answered(session, then, first=await first_of(session, first), at=day)
    return first, reply


@pytest.mark.usefixtures("switched_on")
class TestAfterALetter:
    """После уточнения — ничего: следующий ответ человеку, отказ — в отказ. После таймера —
    уточнение можно, второго таймера нет."""

    @pytest.mark.parametrize("then", [THEIR_PRICE, LATER_TEXT])
    @pytest.mark.parametrize("was", [State.PENDING, State.SENT, State.CANCELLED])
    async def test_after_a_clarification_nothing_is_parked(
        self, session: AsyncSession, then: str, was: State
    ) -> None:
        _, reply = await parked_then_answered(session, THEIR_PRICE, then, state=was)

        passed = await kind_pass(session, now=NOW + timedelta(days=1))

        assert (passed.read, passed.parked) == (1, 0)
        assert len(await rows(session)) == 1
        reply = await fresh(session, reply)
        assert reply.reviewed_at is None
        assert held_of(reply) == (None, reply_kind_pass.CLARIFIED)

    async def test_after_a_clarification_a_refusal_is_still_refused(
        self, session: AsyncSession
    ) -> None:
        _, reply = await parked_then_answered(session, THEIR_PRICE, REFUSAL, state=State.SENT)

        passed = await kind_pass(session, now=NOW + timedelta(days=1))

        assert (passed.refused, passed.parked) == (1, 0)
        reply = await fresh(session, reply)
        assert (reply.reviewed_by, reply.decision) == (MODEL_BY, ReplyDecision.REFUSED)

    @pytest.mark.parametrize("was", [State.PENDING, State.CANCELLED])
    async def test_after_a_timer_a_clarification_is_parked(
        self, session: AsyncSession, was: State
    ) -> None:
        first, reply = await parked_then_answered(session, LATER_TEXT, THEIR_PRICE, state=was)

        passed = await kind_pass(session, now=NOW + timedelta(days=1))

        assert passed.parked == 1
        assert [(row.kind, row.reply_id) for row in await rows(session)] == [
            (Kind.TIMER, first.id),
            (Kind.CLARIFY, reply.id),
        ]
        reply = await fresh(session, reply)
        assert reply.decision == ReplyDecision.CLARIFIED

    @pytest.mark.parametrize("was", [State.PENDING, State.EXPIRED, State.CANCELLED])
    async def test_there_is_no_second_timer(self, session: AsyncSession, was: State) -> None:
        _, reply = await parked_then_answered(session, LATER_TEXT, LATER_TEXT, state=was)

        await kind_pass(session, now=NOW + timedelta(days=1))

        assert len(await rows(session)) == 1
        reply = await fresh(session, reply)
        assert reply.reviewed_at is None
        assert held_of(reply) == (None, reply_kind_pass.TIMED)


@pytest.mark.usefixtures("switched_on")
class TestEndToEnd:
    async def test_a_parked_clarification_goes_out(self, session: AsyncSession) -> None:
        """Припарковали проходом вида — проход строк отправил уточнение ответом в ветку лида."""
        reply = await answered(session, THEIR_PRICE)
        await kind_pass(session)
        transport = Recording()

        await letters_pass(session, now=LATER, transport=transport)

        [letter] = await letters(session, CLARIFY_STEP)
        assert letter.status is MessageStatus.SENT
        assert letter.answers_reply_id == reply.id
        [out] = transport.seen
        assert (out.to, out.in_reply_to) == (WROTE_TO, inbound(1))
        [row] = await rows(session)
        assert (row.state, row.message_id) == (State.SENT, letter.id)
        assert reply.thread_id is not None
        assert await state(session, reply.thread_id) is ThreadState.LEAD_CLARIFIED

    async def test_an_answer_from_the_site_lifts_the_timer(self, session: AsyncSession) -> None:
        """Таймер поставил проход вида; с сайта ответили — проход строк снял строку и метку, и
        новый ответ ждёт человека."""
        first = await answered(session, LATER_TEXT)
        await kind_pass(session)
        day = NOW + timedelta(days=1)
        reply = await answered(session, QUESTION, first=await first_of(session, first), at=day)

        await letters_pass(session, now=day)
        passed = await kind_pass(session, now=day)

        [row] = await rows(session)
        assert row.state == State.CANCELLED
        first = await fresh(session, first)
        assert (first.reviewed_by, first.reviewed_at, first.decision) == (None, None, None)
        assert passed.parked == 0
        assert reply.thread_id is not None
        assert await state(session, reply.thread_id) is ThreadState.LEAD
