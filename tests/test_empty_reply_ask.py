"""Пустой ответ рекламодателя — без модели, с одним переспросом (10.12.2026, `reply_kind_pass`).

Ответ принимает приём, проход вида ответа узнаёт пустой (`empty_reply.found`) и модель не зовёт:
снимок с отметкой и строкой «Письмо пришло без текста и вложений», а при включённом рубильнике —
переспрос (`lead_park.Kind.EMPTY`): строка `lead_letters` со сроком «сейчас», метка модели и
состояние «пустой ответ — переспросили». Проверяется каждое правило, которое держит переспрос, —
ответ тогда ждёт человека, а снимок говорит почему; письмо уходит ответом в ветку с ящика
переписки; пустой ответ — не лид для выгрузки, пока его не взял человек; кнопки снимают метку;
агент черновика не пишет; экран получает отметку.

Почта — нулевая с записью, модель — подставная: к провайдерам тест не ходит.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from backend.config import lead_letters as lead_letters_cfg
from backend.features.agent.settings import defaults
from backend.features.agent.stages import Conversation, Skip, SkipKind, advertiser_brief
from backend.features.core.domain import MessageStatus, ReplyDecision, Stage, UserRole
from backend.features.core.models.attachment import ReplyAttachmentModel
from backend.features.core.models.outreach import CampaignModel, MessageModel, ReplyModel
from backend.features.letters import lead_letter_texts
from backend.features.letters.chain import EMPTY_ASK_STEP
from backend.features.outreach.thread_state import ThreadState
from backend.features.replies import empty_reply, lead_handoff, reply_kind_pass
from backend.features.replies.empty_reply import LINE
from backend.features.replies.lead_decision import MODEL_BY
from backend.features.replies.lead_letter_shown import shown
from backend.features.replies.lead_park import Kind, State
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession
from tests.conftest import bearer
from tests.test_advertiser_reply import Model
from tests.test_lead_handoff import hook, queue
from tests.test_lead_letter_send import BOX, LATER, THEIR_PRICE, letters, state, take
from tests.test_lead_letter_send import run as letters_pass
from tests.test_lead_letter_texts import GERMAN
from tests.test_lead_park_pass import (
    QUESTION,
    answered,
    fresh,
    held_of,
    inbound,
    kind_pass,
    kinds,
    rows,
    switched_on,
    waits,
)
from tests.test_lead_redirect import WROTE_TO, Recording
from tests.test_lead_refusal import MakeUser, SignIn
from tests.test_letters_advertisers import NOW, sent_offer

__all__ = ["hook", "queue", "switched_on"]  # фикстуры — отсюда их видит pytest

#: Шапка цитаты, которую пишет почта собеседника над нашим письмом.
HEADER = "On Mon, 21 Sep 2026 at 12:00, Max Ro <max@offers.test> wrote:"
#: Кто из наших решает лид кнопкой (`token`).
WHO = "anna@team.example.test"


@pytest.fixture
async def token(make_user: MakeUser, sign_in: SignIn) -> str:
    """Пропуск того, кто решает лид кнопкой."""
    await make_user(WHO, role=UserRole.ADMIN)
    return await sign_in(WHO)


@pytest.fixture
def asking(switched_on: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """Все рубильники писем лиду включены — и переспрос пустого ответа."""
    monkeypatch.setattr(lead_letters_cfg, "EMPTY_ASK_ENABLED", True)


def quoted(letter: MessageModel, *, above: str = "") -> str:
    """Ответ без своих слов: шапка цитаты и наше письмо под «>», над ними — `above`."""
    marks = "\n".join(f"> {line}" for line in (letter.body or "").splitlines())
    return f"{above}{HEADER}\n{marks}\n"


async def empty_answer(
    session: AsyncSession,
    *,
    first: MessageModel | None = None,
    above: str = "",
    at: datetime = NOW,
) -> ReplyModel:
    """Рекламодатель ответил на оффер `first` (или на новый) одной цитатой в минуту `at`."""
    letter = first or await sent_offer(session)
    return await answered(session, quoted(letter, above=above), first=letter, at=at)


def snapshot(*, letter: str | None, held: str | None) -> dict[str, object]:
    return {
        "stage": "advertisers",
        "empty": True,
        "line": LINE,
        "letter": letter,
        "letter_held": held,
    }


@pytest.mark.usefixtures("asking")
class TestTheEmptyReplyIsAsked:
    @pytest.mark.parametrize(
        "above",
        ["", "Sent from my iPhone\n\n", "-- \nAnna Ro\nBrand marketing\n\n"],
        ids=["одна цитата", "приписка телефона", "подпись после «-- »"],
    )
    async def test_no_model_a_mark_and_one_ask_due_now(
        self, session: AsyncSession, above: str
    ) -> None:
        reply = await empty_answer(session, above=above)
        model = Model(kinds())

        passed = await kind_pass(session, model=model)

        assert model.seen == []
        assert (passed.read, passed.empty, passed.parked, passed.refused) == (0, 1, 1, 0)
        reply = await fresh(session, reply)
        assert reply.model_parse == snapshot(letter="empty", held=None)
        assert (reply.reviewed_by, reply.reviewed_at, reply.decision) == (
            MODEL_BY,
            NOW,
            ReplyDecision.EMPTY_ASKED,
        )
        [row] = await rows(session)
        assert (row.kind, row.state, row.reply_id, row.due_at) == (
            Kind.EMPTY,
            State.PENDING,
            reply.id,
            NOW,
        )
        assert reply.thread_id is not None
        assert await state(session, reply.thread_id) is ThreadState.LEAD_EMPTY_ASKED
        # Повтор прохода ответ не берёт: снимок есть, второй строки нет.
        again = await kind_pass(session, model=model)
        assert (again.empty, len(await rows(session)), model.seen) == (0, 1, [])

    async def test_a_word_goes_to_the_model_as_before(self, session: AsyncSession) -> None:
        reply = await empty_answer(session, above="Yes\n\n")
        model = Model(kinds())

        passed = await kind_pass(session, model=model)

        assert (len(model.seen), passed.read, passed.empty) == (1, 1, 0)
        reply = await fresh(session, reply)
        assert "empty" not in (reply.model_parse or {})
        assert await rows(session) == []

    async def test_a_file_is_an_answer_even_if_not_kept(self, session: AsyncSession) -> None:
        reply = await empty_answer(session)
        session.add(
            ReplyAttachmentModel(reply_id=reply.id, name="price.pdf", accepted=False, reason="big")
        )
        await session.commit()
        model = Model(kinds())

        assert not await empty_reply.found(session, reply)
        passed = await kind_pass(session, model=model)
        assert (len(model.seen), passed.empty) == (1, 0)

    async def test_the_ask_goes_as_a_reply_in_the_thread_from_its_box(
        self, session: AsyncSession
    ) -> None:
        first = await sent_offer(session)
        reply = await empty_answer(session, first=first)
        await kind_pass(session)
        transport = Recording()

        await letters_pass(session, now=LATER, transport=transport)

        [letter] = await letters(session, EMPTY_ASK_STEP)
        assert letter.status is MessageStatus.SENT
        assert (letter.thread_id, letter.sender_id, letter.answers_reply_id) == (
            reply.thread_id,
            first.sender_id,
            reply.id,
        )
        assert letter.subject == f"Re: {first.subject}"
        assert (letter.body or "").startswith(
            "Hi,\n\nThank you for getting back to me. Your reply came through empty on my side"
        )
        assert (
            letter.idempotency_key == f"advertisers:brand.example.test:empty-ask:{first.thread_id}"
        )
        assert letter.next_action_at is None  # добивок после него нет
        [out] = transport.seen
        assert (out.to, out.from_email, out.in_reply_to) == (WROTE_TO, BOX, inbound(1))
        [row] = await rows(session)
        assert (row.state, row.message_id, row.decided_at) == (State.SENT, letter.id, LATER)
        assert first.thread_id is not None
        said = (await shown(session, [first.thread_id]))[first.thread_id]
        assert said.words == f"Пустой ответ: система переспросила {LATER:%d.%m}, ждём ответа"
        assert await state(session, first.thread_id) is ThreadState.LEAD_EMPTY_ASKED


@pytest.mark.usefixtures("asking")
class TestTheReplyWaitsForAHuman:
    """Переспрос держит правило — ответ ждёт человека, строка под ним та же, модель не звали."""

    async def test_the_switch_is_off(
        self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(lead_letters_cfg, "EMPTY_ASK_ENABLED", False)
        reply = await empty_answer(session)
        model = Model(kinds())

        passed = await kind_pass(session, model=model)

        assert (model.seen, passed.empty, passed.parked) == ([], 1, 0)
        await waits(session, reply, reply_kind_pass.SWITCHED_OFF)
        assert reply.model_parse == snapshot(letter=None, held=reply_kind_pass.SWITCHED_OFF)
        assert reply.thread_id is not None
        assert await state(session, reply.thread_id) is ThreadState.LEAD

    async def test_the_text_is_not_approved(
        self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setitem(lead_letter_texts.APPROVED, "empty-ask", False)
        reply = await empty_answer(session)

        await kind_pass(session)

        await waits(session, reply, reply_kind_pass.NOT_APPROVED)

    async def test_the_reply_is_stale(self, session: AsyncSession) -> None:
        reply = await empty_answer(session)

        await kind_pass(session, now=NOW + timedelta(hours=lead_letters_cfg.FRESH_HOURS + 1))

        await waits(
            session, reply, reply_kind_pass.STALE.format(hours=lead_letters_cfg.FRESH_HOURS)
        )

    async def test_an_earlier_reply_waits_for_a_human(self, session: AsyncSession) -> None:
        first = await sent_offer(session)
        await answered(session, QUESTION, first=first, at=NOW - timedelta(hours=1))
        reply = await empty_answer(session, first=first)

        await kind_pass(session)

        await waits(session, reply, reply_kind_pass.EARLIER)

    async def test_a_lead_letter_is_on_its_way(self, session: AsyncSession) -> None:
        first = await sent_offer(session)
        await answered(session, THEIR_PRICE, first=first, at=NOW - timedelta(hours=1))
        await kind_pass(session)  # уточнение предложения встало и ещё не ушло
        reply = await empty_answer(session, first=first)

        await kind_pass(session)

        assert [(row.kind, row.state) for row in await rows(session)] == [
            (Kind.CLARIFY, State.PENDING)
        ]
        reply = await fresh(session, reply)
        assert (reply.reviewed_at, held_of(reply)) == (None, (None, reply_kind_pass.ON_WAY))

    async def test_the_second_empty_reply(self, session: AsyncSession) -> None:
        first = await sent_offer(session)
        await empty_answer(session, first=first)
        await kind_pass(session)
        await letters_pass(session, now=LATER)
        later = LATER + timedelta(hours=1)
        reply = await empty_answer(session, first=first, at=later)

        await kind_pass(session, now=later)
        await letters_pass(session, now=later)

        reply = await fresh(session, reply)
        assert (reply.reviewed_at, held_of(reply)) == (None, (None, reply_kind_pass.SECOND_EMPTY))
        assert len(await letters(session, EMPTY_ASK_STEP)) == 1
        assert first.thread_id is not None
        assert await state(session, first.thread_id) is ThreadState.LEAD

    async def test_the_first_letter_of_the_campaign_is_not_english(
        self, session: AsyncSession
    ) -> None:
        first = await sent_offer(session)
        campaign = await session.get(CampaignModel, first.campaign_id)
        assert campaign is not None
        campaign.letter_template = GERMAN
        await session.commit()
        reply = await empty_answer(session, first=first)

        await kind_pass(session)

        await waits(session, reply, reply_kind_pass.NOT_ENGLISH)


@pytest.mark.usefixtures("asking")
class TestAHumanDecides:
    async def test_not_a_lead_for_the_export_until_a_human_takes_it(
        self, session: AsyncSession
    ) -> None:
        reply = await empty_answer(session)
        await kind_pass(session)

        assert await lead_handoff.leads(session) == []

        await take(session, reply, now=LATER)
        [lead] = await lead_handoff.leads(session)
        assert lead.lead_id == reply.id

    async def test_the_thread_shows_the_mark_and_take_lifts_the_parking(
        self, session: AsyncSession, client: AsyncClient, token: str, queue: object
    ) -> None:
        reply = await empty_answer(session)
        await kind_pass(session)

        view = await client.get(f"/api/threads/{reply.thread_id}", headers=bearer(token))

        assert view.status_code == 200, view.text
        card, [incoming] = view.json()["card"], view.json()["incoming"]
        assert (card["state"], card["lead_letter"]["kind"]) == ("lead_empty_asked", "empty")
        assert (incoming["empty"], incoming["decision"], incoming["reviewed_by"]) == (
            True,
            "empty_asked",
            MODEL_BY,
        )
        taken = await client.post(f"/api/replies/{reply.id}/lead", headers=bearer(token))
        assert taken.status_code == 200, taken.text
        reply = await fresh(session, reply)
        assert (reply.reviewed_by, reply.decision) == (WHO, None)
        after = (await client.get(f"/api/threads/{reply.thread_id}", headers=bearer(token))).json()
        # Лид взят, а ответ так и пустой: строка под ним остаётся.
        assert (after["card"]["state"], after["incoming"][0]["empty"]) == ("lead_taken", True)

    async def test_refuse_lifts_the_parking(
        self, session: AsyncSession, client: AsyncClient, token: str, queue: object
    ) -> None:
        reply = await empty_answer(session)
        await kind_pass(session)

        refused = await client.post(f"/api/replies/{reply.id}/lead/refuse", headers=bearer(token))

        assert refused.status_code == 200, refused.text
        reply = await fresh(session, reply)
        assert (reply.reviewed_by, reply.decision) == (WHO, ReplyDecision.REFUSED)

    async def test_the_agent_writes_no_draft_to_an_empty_reply(self, session: AsyncSession) -> None:
        first = await sent_offer(session)
        reply = await empty_answer(session, first=first)
        said = await answered(session, "Yes, tell me more.", first=first, at=LATER)

        def talk(one: ReplyModel) -> Conversation:
            assert one.thread_id is not None
            settings = defaults(Stage.ADVERTISERS)
            return Conversation(Stage.ADVERTISERS, one.thread_id, one.id, (), settings)

        assert (await advertiser_brief(session, talk(reply))).skip == Skip(SkipKind.NO_REPLY, LINE)
        assert (await advertiser_brief(session, talk(said))).skip is None
