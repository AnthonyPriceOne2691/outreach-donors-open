"""Письмо лиду без человека словами — в «Диалогах» (`replies/lead_letter_shown.py`, 02.12.2026).

Экран своих правил не держит: что за письмо, ушло ли, до какого дня таймер, а снято, остановлено или
истекло — почему, говорит сервер одной строкой. Проверяется то, чего по зелёному прогону не видно:
у каждого состояния строки — свои слова с датой и причиной, главная строка переписки — та, что ещё
ведёт лида, и карточка приходит в переписке и в списке — с ней экран и скажет, что лид не ответил
на таймер. Экран знает каждое слово вида и состояния — те же, что у сервера.

Данные — выдуманные, домены — в зоне `.example.test`.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from backend.features.core.domain import MessageStatus, UserRole
from backend.features.core.models.access import UserModel
from backend.features.core.models.lead_letter import LeadLetterModel
from backend.features.core.models.outreach import MessageModel
from backend.features.letters.lead_letter_held import REPLIED
from backend.features.letters.lead_letter_send import BOUNCED, NOT_SENT, SWITCHED_OFF
from backend.features.replies import lead_park
from backend.features.replies.lead_letter_shown import shown, words_of
from backend.features.replies.lead_park import Kind, State
from backend.features.replies.pipeline import Inbox
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession
from tests.conftest import bearer
from tests.test_lead_letter_send import LATER, NOW, THEIR_PRICE, TIMER, legal, parked, run
from tests.test_lead_redirect import WROTE_TO, another

__all__ = ["legal"]  # фикстура письма — отсюда её видит pytest

MakeUser = Callable[..., Awaitable[UserModel]]
SignIn = Callable[..., Awaitable[str]]

FRONT = Path(__file__).resolve().parent.parent / "frontend" / "src" / "api" / "leadLetterTypes.ts"

#: Таймер встал 02.12: напоминание — 09.12, ответа на него ждём до 16.12.
PARKED = datetime(2026, 12, 2, 12, 0, tzinfo=NOW.tzinfo)
REMINDED = PARKED + timedelta(days=7)
DEADLINE = REMINDED + timedelta(days=7)


def row(kind: Kind, state: State, *, reason: str | None = None) -> LeadLetterModel:
    """Строка письма лиду без базы: уточнение и переспрос — со сроком «сейчас», таймер — к
    напоминанию, а после него — к концу ожидания ответа."""
    after = state in (State.SENT, State.EXPIRED) and kind is Kind.TIMER
    due = DEADLINE if after else (REMINDED if kind is Kind.TIMER else PARKED)
    return LeadLetterModel(
        id=1,
        reply_id=61,
        thread_id=9,
        kind=kind,
        state=state,
        due_at=due,
        message_id=77 if state is not State.PENDING else None,
        reason=reason,
        decided_at=None,
    )


def letter(status: MessageStatus, sent_at: datetime | None = None) -> MessageModel:
    return MessageModel(id=77, status=status, sent_at=sent_at)


REPLIED_ON = REPLIED.format(at=PARKED + timedelta(days=1))
STOP_LISTED = NOT_SENT.format(why="адрес в стоп-листе")
#: Подпись не задана: письмо не завелось, строка ждёт паузу — слова прохода сами называют письмо.
NOT_READY = "Напоминание по таймеру в переписке №9 пока не отправить: подпись не задана"

WORDS = [
    (
        row(Kind.CLARIFY, State.PENDING),
        None,
        "Уточним предложение — письмо уйдёт ближайшим проходом",
    ),
    (
        row(Kind.CLARIFY, State.LETTER, reason="ждёт рабочего времени получателей"),
        letter(MessageStatus.QUEUED),
        "Уточним предложение: ждёт рабочего времени получателей",
    ),
    (
        row(Kind.CLARIFY, State.LETTER),
        letter(MessageStatus.SENDING),
        "Уточнение предложения отправляется — почта ещё не сказала, ушло ли",
    ),
    (
        row(Kind.CLARIFY, State.SENT),
        letter(MessageStatus.DELIVERED, PARKED),
        "Уточнили предложение — письмо ушло 02.12",
    ),
    (
        row(Kind.CLARIFY, State.CANCELLED, reason=REPLIED_ON),
        None,
        "Уточнение предложения снято: с того же сайта ответили 03.12.2026 — ответ идёт обычным "
        "путём",
    ),
    (
        row(Kind.CLARIFY, State.STOPPED, reason=BOUNCED),
        letter(MessageStatus.BOUNCED, PARKED),
        "Уточнение предложения остановлено: письмо не дошло: отказ доставки — лид снова ждёт "
        "человека",
    ),
    (
        row(Kind.TIMER, State.PENDING),
        None,
        "Лид на таймере до 09.12 — напоминание ждёт срока",
    ),
    (
        row(Kind.TIMER, State.PENDING, reason=NOT_READY),
        None,
        NOT_READY,
    ),
    (
        row(Kind.TIMER, State.LETTER),
        letter(MessageStatus.QUEUED),
        "Напомним по таймеру — письмо уйдёт ближайшим проходом",
    ),
    (
        row(Kind.TIMER, State.SENT),
        letter(MessageStatus.SENT, REMINDED),
        "Напомнили по таймеру 09.12 — ждём ответа лида до 16.12",
    ),
    (
        row(Kind.TIMER, State.EXPIRED),
        letter(MessageStatus.DELIVERED, REMINDED),
        "Лид не ответил на таймер — снова ждёт человека: напомнили 09.12, ответа нет",
    ),
    (
        row(Kind.TIMER, State.EXPIRED),
        None,
        "Лид не ответил на таймер — снова ждёт человека",
    ),
    (
        row(Kind.TIMER, State.CANCELLED, reason=SWITCHED_OFF),
        None,
        "Таймер снят: рубильник выключен — лид снова ждёт человека",
    ),
    (
        row(Kind.TIMER, State.CANCELLED),
        None,
        "Таймер снят: причина не записана",
    ),
    (
        row(Kind.TIMER, State.STOPPED, reason=STOP_LISTED),
        letter(MessageStatus.STOPPED),
        "Напоминание по таймеру остановлено: письмо не ушло: адрес в стоп-листе — лид снова ждёт "
        "человека",
    ),
    # Переспрос пустого ответа (10.12.2026): уходит сразу, как уточнение; слова — в его роде.
    (
        row(Kind.EMPTY, State.PENDING),
        None,
        "Пустой ответ: переспросим — письмо уйдёт ближайшим проходом",
    ),
    (
        row(Kind.EMPTY, State.LETTER, reason="ждёт рабочего времени получателей"),
        letter(MessageStatus.QUEUED),
        "Пустой ответ: переспросим — ждёт рабочего времени получателей",
    ),
    (
        row(Kind.EMPTY, State.LETTER),
        letter(MessageStatus.SENDING),
        "Переспрос пустого ответа отправляется — почта ещё не сказала, ушло ли",
    ),
    (
        row(Kind.EMPTY, State.SENT),
        letter(MessageStatus.DELIVERED, PARKED),
        "Пустой ответ: система переспросила 02.12, ждём ответа",
    ),
    (
        row(Kind.EMPTY, State.CANCELLED, reason=SWITCHED_OFF),
        None,
        "Переспрос пустого ответа снят: рубильник выключен — лид снова ждёт человека",
    ),
    (
        row(Kind.EMPTY, State.STOPPED, reason=BOUNCED),
        letter(MessageStatus.BOUNCED, PARKED),
        "Переспрос пустого ответа остановлен: письмо не дошло: отказ доставки — лид снова ждёт "
        "человека",
    ),
]


@pytest.mark.parametrize(("one", "its_letter", "words"), WORDS)
def test_each_state_says_what_the_letter_is_and_why(
    one: LeadLetterModel, its_letter: MessageModel | None, words: str
) -> None:
    said = words_of(one, its_letter)

    assert said.words == words
    assert (said.kind, said.state, said.reply_id) == (one.kind, one.state, 61)
    assert said.letter_id == one.message_id
    # Срок — у таймера: до напоминания, после него — до конца ожидания. Уточнение уходит сразу.
    assert said.due_at == (one.due_at if one.kind == Kind.TIMER else None)


@pytest.mark.usefixtures("legal")
async def test_the_thread_shows_the_row_that_still_leads_the_lead(session: AsyncSession) -> None:
    lead = await parked(session, Kind.TIMER)
    got = await Inbox(session, now=LATER).accept(
        another(lead.first, THEIR_PRICE, sender=WROTE_TO, message_id="<in-2@brand.example.test>")
    )
    # Уточнение по второму ответу — новее, но уже снято: таймер всё ещё ведёт лида.
    session.add(
        LeadLetterModel(
            reply_id=got.reply_id,
            thread_id=lead.thread,
            kind=Kind.CLARIFY,
            state=State.CANCELLED,
            due_at=LATER,
            reason=SWITCHED_OFF,
        )
    )
    await session.commit()

    said = (await shown(session, [lead.thread]))[lead.thread]
    assert (said.kind, said.state) == (Kind.TIMER, State.PENDING)
    assert said.words == f"Лид на таймере до {NOW + TIMER:%d.%m} — напоминание ждёт срока"
    assert said.due_at == NOW + TIMER

    # Таймер кончился — обе строки в прошлом, и главная — последняя.
    lead.row.state = State.EXPIRED
    await session.commit()
    said = (await shown(session, [lead.thread]))[lead.thread]
    assert (said.kind, said.reply_id) == (Kind.CLARIFY, got.reply_id)
    # Чужие переписки не спрошены — их нет; без номеров — все, где строка есть.
    assert await shown(session, [lead.thread + 1]) == {}
    assert set(await shown(session)) == {lead.thread}


@pytest.mark.usefixtures("legal")
async def test_the_sent_clarification_names_its_day(session: AsyncSession) -> None:
    lead = await parked(session, Kind.CLARIFY)
    await run(session, now=LATER)

    said = (await shown(session, [lead.thread]))[lead.thread]

    assert said.state is State.SENT
    assert said.words == f"Уточнили предложение — письмо ушло {LATER:%d.%m}"
    assert said.letter_id is not None
    assert said.due_at is None


@pytest.mark.usefixtures("legal")
async def test_dialogs_get_the_card_in_the_thread_and_in_the_list(
    session: AsyncSession, client: AsyncClient, make_user: MakeUser, sign_in: SignIn
) -> None:
    lead = await parked(session, Kind.TIMER)
    await make_user("admin@ours.example.test", role=UserRole.ADMIN)
    token = await sign_in("admin@ours.example.test")

    view = await client.get(f"/api/threads/{lead.thread}", headers=bearer(token))

    assert view.status_code == 200, view.text
    card = view.json()["card"]
    assert card["state"] == "lead_timer"
    assert card["lead_letter"] == {
        "kind": "timer",
        "state": "pending",
        "words": f"Лид на таймере до {NOW + TIMER:%d.%m} — напоминание ждёт срока",
        "reply_id": lead.reply.id,
        "letter_id": None,
        "due_at": (NOW + TIMER).isoformat().replace("+00:00", "Z"),
    }

    # Таймер истёк: метки сняты, лид снова ждёт человека — а список говорит почему.
    lead.row.state = State.EXPIRED
    await lead_park.lift(session, lead.row)
    await session.commit()
    listed = await client.get("/api/threads", headers=bearer(token))

    assert listed.status_code == 200, listed.text
    [one] = [thread for thread in listed.json() if thread["id"] == lead.thread]
    assert one["state"] == "lead"
    assert one["lead_letter"]["state"] == "expired"
    assert one["lead_letter"]["words"] == "Лид не ответил на таймер — снова ждёт человека"


def _union(name: str) -> set[str]:
    found = re.search(rf"export type {name} =([^;]+);", FRONT.read_text(encoding="utf-8"))
    assert found is not None, name
    return set(re.findall(r"'([a-z_]+)'", found.group(1)))


def test_the_screen_knows_every_kind_and_state() -> None:
    assert _union("LeadLetterKind") == {kind.value for kind in Kind}
    assert _union("LeadLetterState") == {state.value for state in State}
