"""Лид рекламодателя без человека: письмо-уточнение или таймер вместо «ждёт человека».

Вид ответа (`replies/advertiser_reply.py`) называет, что человек ответил на наше первое письмо. Два
вида продолжаются без человека — неизменяемым письмом в ту же переписку, с её ящика
(`letters/lead_letter_texts.py`):

- **их прайс** (`their_price`) — прислали цену размещения у себя или не поняли, что мы предлагаем:
  уходит уточнение предложения, и лид ждёт ответа на него. Второго уточнения нет;
- **«позже»** (`later`) — «передали команде, вернёмся»: лид на таймере. Срок без ответа с того же
  сайта — одно напоминание; ещё срок без ответа — лид снова ждёт человека.

Третье письмо — не по виду ответа: **пустой ответ** (`replies/empty_reply.py`, 10.12.2026) — без
текста и вложений. Уходит переспрос, сразу; второго переспроса в переписке нет.

Строка `lead_letters` — на ответ, по которому лид припаркован: вид, состояние, срок, письмо и почему
снято. Одно уточнение и один таймер на переписку: снятый таймер заново не ставится. Ведёт строку
проход писем лиду (`letters/lead_letter_send.py`).

**Парковка — метка модели на ответах диалога** (`lead_decision.parked`): «кто и когда» модели и
слово вида (`DECISIONS`). Строка кончилась, а лид не ответил — метки вида снимаются (`lift`), и лид
снова ждёт человека.

Здесь — словарь строки, парковка (`park`) и снятие меток. Паркует проход вида ответа
(`reply_kind_pass.py`): уверенный вид, рубильник письма включён (`config/lead_letters.py`), текст
утверждён, ответ свежий и последний с сайта, правило снятия письма молчит (`lead_letter_held`), и
раньше в переписке никто не ждёт человека (`earlier_waiting`).

**Ранний ждущий ответ держит лид у человека** (03.12.2026). Метка письма на ранних ответах
спрятала бы от человека вопрос, заданный до «позже» или прайса, — о нашей цене, о сути — на срок
письма: таймер с напоминанием — две недели. Поэтому парковка ранние ответы не закрывает, а при
ждущем раннем ответе её нет вовсе: диалог целиком решает человек.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from enum import StrEnum

from sqlalchemy import ColumnElement, and_, exists, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import lead_letters as cfg
from backend.features.core.domain import ReplyDecision, ReplyKind
from backend.features.core.models.lead_letter import LeadLetterModel
from backend.features.core.models.outreach import ReplyModel
from backend.features.replies.lead_decision import MODEL_BY
from backend.features.replies.lead_refusal import cover_earlier, waiting_before
from backend.features.replies.repository import ReplyRepository


class Kind(StrEnum):
    """Какое письмо ведёт лид (`lead_letters.kind`)."""

    #: Уточнение предложения: ответ — их прайс или непонимание; письмо уходит сразу.
    CLARIFY = "clarify"
    #: Таймер «свяжемся позже»: напоминание — к сроку, если ответа с того же сайта нет.
    TIMER = "timer"
    #: Переспрос пустого ответа: ответ без текста и вложений; письмо уходит сразу.
    EMPTY = "empty"


class State(StrEnum):
    """Где строка в жизни лида (`lead_letters.state`)."""

    #: Ждёт срока (`due_at`): у уточнения — сразу, у таймера — срок после ответа. Письма нет.
    PENDING = "pending"
    #: Письмо заведено (`message_id`) и ждёт отправки: окна получателя и лимитов ящика.
    LETTER = "letter"
    #: Письмо ушло. Уточнение на этом кончается; таймер ждёт ответа ещё срок (`due_at`).
    SENT = "sent"
    #: Таймер: напоминание ушло, а срок после него прошёл без ответа — лид снова ждёт человека.
    EXPIRED = "expired"
    #: Снято: пришёл ответ с того же сайта, лид решил человек или рубильник выключили — почему,
    #: словами в `reason`.
    CANCELLED = "cancelled"
    #: Письмо не ушло или не дошло: остановлено, отказ доставки — почему, словами в `reason`.
    STOPPED = "stopped"


#: Слово решения у ответов, по которым лид припаркован (`replies.decision`), — у каждого вида своё.
DECISIONS: dict[Kind, ReplyDecision] = {
    Kind.CLARIFY: ReplyDecision.CLARIFIED,
    Kind.TIMER: ReplyDecision.TIMER,
    Kind.EMPTY: ReplyDecision.EMPTY_ASKED,
}


def active() -> ColumnElement[bool]:
    """Строка ещё ведёт лида: ждёт срока, её письмо ждёт отправки — или напоминание ушло, и таймер
    ждёт ответа на него. Ушедшее уточнение строку кончает: следующий ответ лида идёт обычным путём."""
    return or_(
        LeadLetterModel.state.in_((State.PENDING, State.LETTER)),
        and_(LeadLetterModel.kind == Kind.TIMER, LeadLetterModel.state == State.SENT),
    )


async def had(session: AsyncSession, thread_id: int | None) -> set[str]:
    """Какие письма лиду уже были в переписке — в любом состоянии: одно уточнение и один таймер на
    переписку, снятый тоже в счёт."""
    found = await session.scalars(
        select(LeadLetterModel.kind).where(LeadLetterModel.thread_id == thread_id)
    )
    return set(found.all())


async def on_way(session: AsyncSession, thread_id: int | None) -> bool:
    """Идёт ли в переписке письмо лиду: строка ждёт срока или её письмо ждёт отправки."""
    return bool(
        await session.scalar(
            select(
                exists().where(
                    LeadLetterModel.thread_id == thread_id,
                    LeadLetterModel.state.in_((State.PENDING, State.LETTER)),
                )
            )
        )
    )


async def earlier_waiting(session: AsyncSession, reply: ReplyModel) -> bool:
    """Ждёт ли человека другой ответ переписки, пришедший не позже `reply`. Ждёт — лид не
    паркуется: письмо системы спрятало бы ранний вопрос на свой срок (`waiting_before`)."""
    if reply.thread_id is None:
        return False
    return bool(await session.scalar(select(exists().where(waiting_before(reply)))))


async def park(
    session: AsyncSession, reply: ReplyModel, kind: Kind, *, now: datetime
) -> LeadLetterModel:
    """Припарковать лид по ответу `reply`: строка вида `kind` ждёт срока — уточнение и переспрос
    сразу, таймер `TIMER_DAYS` дней после ответа, — а на ответе метка модели вида (`DECISIONS`).
    Ранние ответы метка не закрывает, в отличие от отказа модели: при ждущем раннем ответе проход
    не паркует (`earlier_waiting`).

    Проверка — та же, что у кнопок (`ReplyRepository.open_lead`, под замком строки): ответ успели
    решить, пока модель читала, — `LeadError`, и строки нет. Без фиксации — её делает вызывающий,
    вместе со снимком вида ответа."""
    await ReplyRepository(session).open_lead(reply)
    due = reply.created_at + timedelta(days=cfg.TIMER_DAYS) if kind is Kind.TIMER else now
    row = LeadLetterModel(
        reply_id=reply.id, thread_id=reply.thread_id, kind=kind, state=State.PENDING, due_at=due
    )
    session.add(row)
    reply.reviewed_by, reply.reviewed_at, reply.decision = MODEL_BY, now, DECISIONS[kind]
    await session.flush()
    return row


async def lift(session: AsyncSession, row: LeadLetterModel) -> int:
    """Снять метки вида строки `row` с ответов её переписки: лид снова ждёт человека. Сколько снято.

    Снимаются только наши — «кто» модели и слово вида строки: решение человека, отказ модели и
    метка другого вида остаются. **Последний ответ диалога уже решён** (взят, в отказе, у письма
    системы) — ранние ждущие получают его решение (`cover_earlier`): иначе снятые метки оставили бы
    диалог «ждёт человека» под решённым ответом. Без фиксации — её делает вызывающий."""
    lifted = await session.execute(
        update(ReplyModel)
        .where(
            ReplyModel.thread_id == row.thread_id,
            ReplyModel.reviewed_by == MODEL_BY,
            ReplyModel.decision == DECISIONS[Kind(row.kind)],
        )
        .values(reviewed_by=None, reviewed_at=None, decision=None)
    )
    newest = await session.scalar(
        select(ReplyModel)
        .where(ReplyModel.thread_id == row.thread_id, ReplyModel.kind == ReplyKind.HUMAN)
        .order_by(ReplyModel.created_at.desc(), ReplyModel.id.desc())
        .limit(1)
        .execution_options(populate_existing=True)
    )
    if newest is not None and newest.reviewed_at is not None:
        await cover_earlier(session, newest)
    return int(getattr(lifted, "rowcount", 0) or 0)
