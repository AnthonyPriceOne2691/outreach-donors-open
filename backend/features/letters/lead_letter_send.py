"""Письма лиду рекламодателя без человека уходят сами: проход строк `lead_letters` (02.12.2026).

Строка говорит, какое письмо лиду и к какому сроку (`replies/lead_park.py`); проход ведёт её до
конца — по строке за раз (`thread_send.each_row`: сбой строки — откат её и строка журнала, проход
идёт дальше):

    ждёт срока → письмо в очереди переписки → ушло → у таймера: ждёт ответа ещё срок → истёк
        ↘ снято: с сайта ответили, в диалоге решили, переписку ведут, рубильник выключен
        ↘ остановлено: письмо не ушло или не дошло

**Рубильник вида выключен — строки вида, которые ещё ведут лида, снимаются**: письмо в очереди —
тоже, метки вида снимаются (`lead_park.lift`), и лид снова ждёт человека. Ушедшее письмо остаётся,
каким ушло. Выключены все — проход только снимает (`release_off`): без писем и без почты.

**Отказ доставки ушедшего письма — работа прохода при любом рубильнике** (`in_work`): ушедшее
уточнение строку кончает, но не дошло — лид снова ждёт человека, а не висит «уточнили предложение».

**Снято — по правилу письма лиду** (`lead_letter_held.held`): с того же сайта ответили, в диалоге
решили или переписку ведут. Ждущие строки проход сверяет одним запросом на все (`moved`), а строку,
у которой что-то случилось, и строку, за которую берётся, — по правилу.

**Срок наступил — письмо в очередь переписки** (`lead_letter.letter_for`): у уточнения и переспроса
пустого ответа — сразу, у таймера — напоминание через срок после ответа. Подпись не задана —
строка ждёт паузу (`RETRY_AFTER`); писать в переписку нечем — остановлено.

**Письмо уходит общим путём писем переписки без человека** (`thread_send.attempt`): окно
получателя, ящик переписки и его лимиты, пауза ящика между первыми письмами, молчащий DNS — и та
же отправка (`Sending.send`) со всеми её проверками, ответом в ветку ответа лида. Окна и DNS сама
отправка у писем от `ANSWER_STEP` не смотрит — собеседник ждёт ответа сейчас, — их смотрит общий
путь до неё. Первыми письмами шаги писем лиду не считаются (`outreach/repository.DAILY_STEPS`,
`autosend.rests`): дневной лимит и пауза ящика — от первых писем, а письмо лиду их только ждёт.

**Ушло** — уточнение кончилось; таймер ждёт ответа на напоминание ещё `REMINDER_WAIT_DAYS` от
отправки, и без ответа строка истекает: метка снимается, лид снова ждёт человека, а строка остаётся
— по ней экран скажет «лид не ответил на таймер». Не ушло (отправка сняла: стоп-лист, ящика нет) или
не дошло (отказ доставки) — остановлено, лид снова ждёт человека.
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import ColumnElement, Select, and_, exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import lead_letters as cfg
from backend.features.core.domain import MessageStatus, Stage
from backend.features.core.models.lead_letter import LeadLetterModel
from backend.features.core.models.outreach import MessageModel
from backend.features.letters import lead_letter, lead_letter_held, thread_send
from backend.features.letters.answers import AnswerRefusedError
from backend.features.letters.redirect_letter import NOT_ADVERTISER, Talk, talk_of
from backend.features.letters.sending import NotReadyError, Sending
from backend.features.letters.transport import Mail
from backend.features.replies import lead_park
from backend.features.replies.lead_park import Kind, State

logger = logging.getLogger(__name__)

#: Пауза строки, у которой письмо не завелось (подпись не задана, сбой): проход берёт её не раньше.
RETRY_AFTER = timedelta(minutes=15)

#: Чем кончилась строка или чего ждёт её письмо — словами для строки и экрана.
SWITCHED_OFF = "рубильник выключен — лид снова ждёт человека"
NO_LETTER = "письма строки нет: его удалили — лид снова ждёт человека"
NOT_SENT = "письмо не ушло: {why} — лид снова ждёт человека"
BOUNCED = "письмо не дошло: отказ доставки — лид снова ждёт человека"
UNSURE = "почта не ответила, ушло ли письмо: исход решают на экране «Письма»"
EXPIRED = "на напоминание не ответили {days} дн. — лид снова ждёт человека"
BUILT = "письмо заведено"
LEADS = "строка ведёт лида"


def enabled(kind: Kind) -> bool:
    """Включён ли рубильник письма вида: уточнение — `OUTREACH_ADVERTISER_CLARIFY`, таймер —
    `OUTREACH_ADVERTISER_REMINDER`, переспрос пустого ответа — `OUTREACH_ADVERTISER_EMPTY_ASK`.
    Читается в минуту прохода."""
    switches = {
        Kind.CLARIFY: cfg.CLARIFY_ENABLED,
        Kind.TIMER: cfg.REMINDER_ENABLED,
        Kind.EMPTY: cfg.EMPTY_ASK_ENABLED,
    }
    return switches[kind]


def kinds(*, on: bool) -> list[Kind]:
    """Виды писем с включённым (`on`) или выключенным рубильником."""
    return [kind for kind in Kind if enabled(kind) == on]


@dataclass(slots=True)
class Passed:
    """Итог прохода — для журнала и команды: по шагам — номер переписки → что вышло словами; куда
    пришли строки — состояние → сколько (`moved`)."""

    switched_off: dict[int, str] = field(default_factory=dict)
    watched: dict[int, str] = field(default_factory=dict)
    bounced: dict[int, str] = field(default_factory=dict)
    expired: dict[int, str] = field(default_factory=dict)
    built: dict[int, str] = field(default_factory=dict)
    delivered: dict[int, str] = field(default_factory=dict)
    moved: Counter[str] = field(default_factory=Counter)


@dataclass(slots=True)
class _Release:
    """Снять строку — общее у прохода и у снятия при выключенных рубильниках: почты не нужно, письмо
    из очереди снимается записью. С фиксацией каждой строки. `moved` — куда пришли строки:
    состояние → сколько."""

    session: AsyncSession
    now: datetime
    moved: Counter[str] = field(default_factory=Counter)

    async def release(self, row: LeadLetterModel, state: State, why: str) -> str:
        """Строку — к концу (`state`) с причиной: письмо в очереди снимается, метки вида — тоже, и лид
        снова ждёт человека (`lead_park.lift`)."""
        message = await self._letter(row)
        if message is not None and message.status is MessageStatus.QUEUED:
            await thread_send.stop(self.session, message, why)
        row.state, row.reason, row.decided_at = state, why, self.now
        await lead_park.lift(self.session, row)
        await self.session.commit()
        self.moved[state] += 1
        logger.info("письма лиду: строка №%s — %s: %s", row.id, state.value, why)
        return why

    async def _letter(self, row: LeadLetterModel) -> MessageModel | None:
        if row.message_id is None:
            return None
        return await self.session.get(MessageModel, row.message_id)

    async def switch_off(self, row: LeadLetterModel) -> str:
        """Рубильник вида выключен — строка снята, лид снова ждёт человека."""
        return await self.release(row, State.CANCELLED, SWITCHED_OFF)

    async def bounce(self, row: LeadLetterModel) -> str:
        """Ушедшее письмо строки не дошло — остановлено, лид снова ждёт человека."""
        return await self.release(row, State.STOPPED, BOUNCED)


@dataclass(slots=True)
class _Steps(_Release):
    """Что проход делает со строкой — по шагам, с фиксацией каждого; письма уходят через
    `sending`."""

    sending: Sending = field(kw_only=True)

    async def _leading(self, row: LeadLetterModel) -> Talk | str:
        """Ответ строки с перепиской, если строка всё ещё ведёт лида; нет — строка снята, а вместо
        ответа — почему, словами."""
        talk = await talk_of(self.session, row.reply_id)
        if talk is None or talk.stage is not Stage.ADVERTISERS:
            return await self.release(row, State.STOPPED, NOT_ADVERTISER)
        why = await lead_letter_held.held(self.session, talk)
        if why is not None:
            return await self.release(row, State.CANCELLED, why)
        return talk

    async def watch(self, row: LeadLetterModel) -> str:
        """Ждущая строка, у которой что-то случилось (`lead_letter_held.moved`), — по правилу."""
        found = await self._leading(row)
        return found if isinstance(found, str) else LEADS

    async def expire(self, row: LeadLetterModel) -> str:
        """Таймер: и на напоминание ответа нет — строка истекла, лид снова ждёт человека."""
        found = await self._leading(row)
        if isinstance(found, str):
            return found
        return await self.release(row, State.EXPIRED, EXPIRED.format(days=cfg.REMINDER_WAIT_DAYS))

    async def build(self, row: LeadLetterModel) -> str:
        """Срок строки наступил — письмо в очередь переписки (`lead_letter.letter_for`)."""
        row.tried_at = self.now
        found = await self._leading(row)
        if isinstance(found, str):
            return found
        try:
            message = await lead_letter.letter_for(self.session, Kind(row.kind), found)
        except AnswerRefusedError as exc:
            # Ящик, начавший переписку, удалили: с другого письмо ушло бы незнакомцем.
            logger.info("письма лиду: строка №%s — писать в переписку нечем", row.id)
            return await self.release(row, State.STOPPED, str(exc))
        except NotReadyError as exc:
            # Подпись не задана: письмо не заводится, строка ждёт паузу и пробует снова.
            logger.warning("письма лиду: строка №%s ждёт — %s", row.id, exc)
            row.reason = str(exc)
            await self.session.commit()
            return row.reason
        row.message_id, row.state, row.reason = message.id, State.LETTER, None
        await self.session.commit()
        self.moved[State.LETTER] += 1
        return BUILT

    async def deliver(self, row: LeadLetterModel) -> str:
        """Письмо строки — отправить, если сейчас можно (`thread_send.attempt`), веткой к ответу
        лида; строку — по тому, что стало с письмом."""
        row.tried_at = self.now
        found = await self._leading(row)
        if isinstance(found, str):
            return found
        message = await self._letter(row)
        if message is None:
            return await self.release(row, State.STOPPED, NO_LETTER)
        waiting = None
        if message.status is MessageStatus.QUEUED:
            waiting = await thread_send.attempt(
                self.session,
                self.sending,
                message,
                now=self.now,
                held=None,
                in_reply_to=found.reply.inbound_message_id,
            )
        return await self._settle(row, message, waiting)

    async def _settle(
        self, row: LeadLetterModel, message: MessageModel, waiting: str | None
    ) -> str:
        """Строка — по статусу письма: ушло, не ушло, не дошло — или ждёт, `waiting` словами."""
        if message.status in (MessageStatus.SENT, MessageStatus.DELIVERED):
            row.state, row.reason = State.SENT, None
            if row.kind == Kind.TIMER:
                sent = message.sent_at or self.now
                row.due_at = sent + timedelta(days=cfg.REMINDER_WAIT_DAYS)
            else:
                row.decided_at = self.now
            await self.session.commit()
            self.moved[State.SENT] += 1
            return thread_send.SENT
        if message.status is MessageStatus.BOUNCED:
            return await self.release(row, State.STOPPED, BOUNCED)
        if message.status is MessageStatus.STOPPED:
            why = NOT_SENT.format(why=message.failure_reason or "письмо сняли")
            return await self.release(row, State.STOPPED, why)
        # Ждёт и письмо снятому рекламодателю (`RemovedAdvertiserError`), как у переадресации:
        # общий путь такой отказ не снимает, а держит письмо в очереди.
        row.reason = waiting or UNSURE
        await self.session.commit()
        return row.reason


def _rows(*where: ColumnElement[bool]) -> Select[tuple[int]]:
    return select(LeadLetterModel.id).where(*where)


def _bounced() -> ColumnElement[bool]:
    """Письмо строки ушло, а отказ доставки пришёл после."""
    return exists().where(
        MessageModel.id == LeadLetterModel.message_id,
        MessageModel.status == MessageStatus.BOUNCED,
    )


def in_work() -> ColumnElement[bool]:
    """Строка — дело прохода: ещё ведёт лида (`lead_park.active`) — или её письмо ушло, а отказ
    доставки пришёл после. Ушедшее уточнение строку кончает, но не дошло — лид снова ждёт человека."""
    return or_(lead_park.active(), and_(LeadLetterModel.state == State.SENT, _bounced()))


async def _each(
    session: AsyncSession,
    statement: Select[tuple[int]],
    step: Callable[[LeadLetterModel], Awaitable[str]],
    *,
    what: str,
    limit: int,
    tried: datetime | None = None,
) -> dict[int, str]:
    """Шаг прохода: до `limit` строк запроса `statement` по порядку — каждая через `step`."""
    ids = await session.scalars(statement.order_by(LeadLetterModel.id).limit(limit))
    failed = f"письма лиду: строка №%s — сбой на шаге «{what}»"
    return await thread_send.each_row(
        session, LeadLetterModel, ids.all(), step, failed=failed, tried=tried
    )


async def release_off(session: AsyncSession, *, now: datetime, limit: int) -> Passed:
    """Снять до `limit` строк видов с выключенным рубильником, которые ещё ведут лида, — и тех, чьё
    ушедшее письмо не дошло: письмо в очереди снимается, лид снова ждёт человека. Без писем и без
    почты — так идёт и проход, когда выключены все рубильники (`workers/lead_letter_jobs.py`)."""
    steps = _Release(session, now)
    off = LeadLetterModel.kind.in_(kinds(on=False))
    passed = Passed(moved=steps.moved)
    passed.switched_off = await _each(
        session, _rows(lead_park.active(), off), steps.switch_off, what="снятие", limit=limit
    )
    gone = _rows(off, LeadLetterModel.state == State.SENT, _bounced())
    passed.bounced = await _each(session, gone, steps.bounce, what="отказ доставки", limit=limit)
    return passed


async def run(session: AsyncSession, transports: Mail, *, now: datetime, limit: int) -> Passed:
    """Один проход, каждый шаг — до `limit` строк: снять строки выключенных видов (`release_off`) и
    ждущие, у которых что-то случилось; ушедшие письма, которые не дошли, и истёкшие таймеры;
    завести письма, чей срок наступил; отправить письма, которые ждут."""
    passed = await release_off(session, now=now, limit=limit)
    sending = Sending(session, transports, now=now)
    steps = _Steps(session, now, passed.moved, sending=sending)

    async def each(
        statement: Select[tuple[int]],
        step: Callable[[LeadLetterModel], Awaitable[str]],
        what: str,
        *,
        tried: datetime | None = None,
    ) -> dict[int, str]:
        return await _each(session, statement, step, what=what, limit=limit, tried=tried)

    on = LeadLetterModel.kind.in_(kinds(on=True))
    sent = (on, LeadLetterModel.state == State.SENT)
    due = LeadLetterModel.due_at <= now
    retry = or_(LeadLetterModel.tried_at.is_(None), LeadLetterModel.tried_at <= now - RETRY_AFTER)
    passed.watched = await each(
        lead_letter_held.moved().where(lead_park.active(), on), steps.watch, "сверка"
    )
    passed.bounced |= await each(_rows(*sent, _bounced()), steps.bounce, "отказ доставки")
    timer = LeadLetterModel.kind == Kind.TIMER
    passed.expired = await each(_rows(*sent, timer, due), steps.expire, "срок таймера")
    pending = LeadLetterModel.state == State.PENDING
    passed.built = await each(_rows(on, pending, due, retry), steps.build, "письмо", tried=now)
    letter = LeadLetterModel.state == State.LETTER
    passed.delivered = await each(_rows(on, letter), steps.deliver, "отправка")
    return passed
