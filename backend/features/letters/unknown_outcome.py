"""Исход неизвестен: письмо «отправляется», а ушло ли оно — неизвестно.

Так выглядит обрыв связи посреди передачи письма почте (`Sending._hand_over`):
платформа могла принять письмо до того, как потерялся её ответ, ключа
идемпотентности у неё нет, и повтор вслепую — второе письмо тому же донору.
Поэтому письмо остаётся в «отправляется», и до 07.10.2026 из этого состояния
его не выводило ничто — ни экран, ни кнопка, ни автоматика. С отправкой
очереди пачкой (#191) это стало дырой: зависшее письмо держит своего
адресата навсегда — второе письмо ему не собирается (`attempts.PENDING`),
добивка не идёт.

Выходов три, и ушедшим письмо записывается тем же путём, что обычная
отправка (`settle.py`):

- **событие платформы** по письму (`events.py`) — доказательство, что
  платформа письмо приняла: наш номер письма уезжает в `custom_args`
  и возвращается в каждом её событии, а события по письму, которого она
  не принимала, ей взять неоткуда. Дальше событие делает своё, как
  с любым ушедшим письмом: «доставлено», «не дошло», жалоба;
- **«Ушло»** — человек нашёл письмо в журнале платформы;
- **«Вернуть в очередь»** — не нашёл: письмо снова ждёт отправки. Если оно
  всё же ушло, адресат получит его второй раз — окно подтверждения на экране
  говорит это прямо.

**Событие, пришедшее после «Вернуть в очередь», письмо с очереди снимает**
(07.10.2026). Письмо, которое человек не нашёл в журнале, а платформа о нём
сообщила, на деле ушло: оно записывается ушедшим тем же путём и выходит из
очереди захватом — пачка, взявшая его в ту же минуту, получает «уже не
в очереди» (`settle.py`). Для этого возврат оставляет в строке ящик
и `Message-ID` попытки: с них идут добивка и ветка переписки. Опоздает
событие и к повторной отправке — второе письмо уже не вернуть.

**Время ухода — начало передачи, а не минута решения.** Человек может
разобрать письмо назавтра, а ушло оно тогда, когда его отдали почте: от этого
времени считаются срок добивки и дневной лимит ящика. Начало передачи —
`updated_at` письма в «отправляется»: захват (`Sending._claim`) — последняя
запись в его строку, следующая выводит письмо из этого состояния.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any

from sqlalchemy import Select, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from backend.features.access.repository import AccessRepository
from backend.features.core.domain import AuditAction, MessageStatus, Stage, ThreadStatus
from backend.features.core.models.domain import DomainModel
from backend.features.core.models.donor import ContactModel
from backend.features.core.models.outreach import (
    CampaignModel,
    MessageModel,
    SenderModel,
    ThreadModel,
)
from backend.features.letters import settle
from backend.features.letters.chain import (
    ANSWER_STEP,
    CHAINABLE,
    CLARIFY_STEP,
    EMPTY_ASK_STEP,
    FIRST_STEP,
    MAX_STEPS,
    RECHECK_STEP,
    REDIRECT_STEP,
    REMINDER_STEP,
    kind_of,
)
from backend.features.letters.draft import split_audience
from backend.features.letters.repository import UnknownLetterError, letter_leads
from backend.features.letters.sendgrid import SendGridTransport

logger = logging.getLogger(__name__)

#: Сколько письмо висит в «отправляется», прежде чем его исход решает человек.
#: Обычная передача держит письмо там секунды, худшая — три попытки по 30 с
#: и паузы до 30 с между ними (`sendgrid.py`), две с половиной минуты. Раньше
#: решать нельзя: письмо может быть ещё в пути, и «вернуть в очередь» отправило
#: бы его второй раз рядом с идущей передачей. Пять минут — вдвое больше худшей
#: передачи, и событие платформы за это время обычно успевает решить исход само.
STUCK_AFTER = timedelta(minutes=5)
#: То же в минутах — для слов экрана и остановки пачки.
STUCK_MINUTES = int(STUCK_AFTER.total_seconds() // 60)

#: Потолок списка — как у очереди на экране (`LetterRepository.queued`):
#: десятки зависших писем бывают только при поломке, и тогда смотрят первые.
STUCK_LIMIT = 200

#: Чем письмо уходило. Исход бывает неизвестен только у настоящей платформы:
#: нулевой транспорт никуда не передаёт и не обрывается.
PLATFORM = SendGridTransport.name

#: Состояния словами экрана (`MESSAGE_STATUSES` фронта) — для отказа.
_STATUS_WORDS = {
    MessageStatus.QUEUED: "в очереди",
    MessageStatus.SENT: "принято платформой",
    MessageStatus.DELIVERED: "доставлено",
    MessageStatus.BOUNCED: "отказ доставки",
    MessageStatus.STOPPED: "остановлено",
}


class Outcome(StrEnum):
    """Что человек нашёл в журнале платформы."""

    SENT = "sent"
    QUEUED = "queued"


class ResolveError(RuntimeError):
    """Исход письма решать нельзя: он уже известен или письмо может быть в пути."""


@dataclass(frozen=True, slots=True)
class StuckLetter:
    """Письмо в «отправляется» и то, по чему его ищут в журнале платформы."""

    message: MessageModel
    host: str
    #: Кому: строка `contacts`, у письма цепочки продаж в списке — адрес лида (`letter_leads`).
    email: str | None
    sender_email: str | None
    campaign: str
    #: Когда началась передача почте.
    since: datetime

    @property
    def what(self) -> str:
        """Какое это письмо — словами: решение по добивке и ответу разное."""
        return kind_of(self.message.step)


@dataclass(frozen=True, slots=True)
class Resolution:
    """Чем кончилось решение человека — состоянием и словами для экрана."""

    letter: StuckLetter
    status: MessageStatus
    said: str


def _letters() -> Select[Any]:
    return (
        select(
            MessageModel,
            DomainModel.host,
            ContactModel.email,
            SenderModel.email,
            CampaignModel.name,
        )
        .join(DomainModel, DomainModel.id == MessageModel.domain_id)
        .join(CampaignModel, CampaignModel.id == MessageModel.campaign_id)
        .outerjoin(ContactModel, ContactModel.id == MessageModel.contact_id)
        .outerjoin(SenderModel, SenderModel.id == MessageModel.sender_id)
    )


def _stuck_letter(row: Any) -> StuckLetter:
    message, host, email, sender_email, campaign = row
    return StuckLetter(
        message=message,
        host=host,
        email=email,
        sender_email=sender_email,
        campaign=campaign,
        since=message.updated_at,
    )


async def stuck(
    session: AsyncSession,
    *,
    stage: Stage,
    audience: str | None = None,
    now: datetime | None = None,
    limit: int = STUCK_LIMIT,
) -> list[StuckLetter]:
    """Письма этапа, висящие в «отправляется» дольше `STUCK_AFTER`, старые первыми.

    `audience` — только рассылок этой аудитории (`campaigns.audience`): письмо
    бизнеса ниши, на котором встала его пачка, ждёт решения на его вкладке, а не
    среди писем по найденной ссылке. Не названа или этап не второй — все письма
    этапа (`split_audience`).

    «Кому» письма цепочки продаж — адрес лида (`letter_leads`): по нему письмо ищут в журнале
    платформы, а строки `contacts` у письма продаж нет. Журнал решения по письму (`_one`) берёт
    адрес, как прежде, из `contacts`.
    """
    edge = (now or datetime.now(UTC)) - STUCK_AFTER
    statement = _letters().where(
        MessageModel.status == MessageStatus.SENDING,
        CampaignModel.stage == stage,
        MessageModel.updated_at <= edge,
    )
    audience = split_audience(stage, audience)
    if audience is not None:
        statement = statement.where(CampaignModel.audience == audience)
    rows = await session.execute(
        statement.order_by(MessageModel.updated_at, MessageModel.id).limit(limit)
    )
    return await _addressed(session, stage, [_stuck_letter(row) for row in rows.all()])


async def _addressed(
    session: AsyncSession, stage: Stage, letters: list[StuckLetter]
) -> list[StuckLetter]:
    """Письма цепочки продаж — с адресом лида (`letter_leads`), остальные — как были."""
    leads = await letter_leads(session, [(found.message, stage, found.email) for found in letters])
    return [
        replace(found, email=leads[found.message.id]) if found.message.id in leads else found
        for found in letters
    ]


async def _one(session: AsyncSession, letter_id: int) -> StuckLetter:
    found = (await session.execute(_letters().where(MessageModel.id == letter_id))).first()
    if found is None:
        raise UnknownLetterError(f"Письма №{letter_id} нет")
    return _stuck_letter(found)


def _witness(letter: StuckLetter, *, how: str) -> settle.Witness:
    return settle.Witness(
        host=letter.host,
        email=letter.email,
        sender_email=letter.sender_email,
        transport=PLATFORM,
        real=True,
        how=how,
    )


async def settle_by_event(
    session: AsyncSession, message: MessageModel, *, kind: str, at: datetime
) -> bool:
    """Событие платформы по письму в «отправляется» или в очереди: записать его ушедшим.

    Время ухода из «отправляется» — начало передачи. Из очереди — время
    самого события (`at`): начало передачи затёрто возвратом в очередь.
    Ложь — письмо секундой раньше вывел другой путь; тогда оно перечитывается,
    и событие применяется к тому, что в базе, а не к прочитанному до захвата.
    """
    letter = await _one(session, message.id)
    was = message.status
    moment, how = _by_event(letter, kind=kind, at=at)
    done = await settle.record_sent(
        session,
        message,
        moment=moment,
        provider_id=None,
        author_id=None,
        witness=_witness(letter, how=how),
        was=was,
    )
    if not done:
        await session.refresh(message)
        return False
    if was is MessageStatus.QUEUED:
        await _close_resend(session, message)
    logger.info("письма: письмо №%s ушло — исход выяснен: %s", message.id, how)
    return True


def _by_event(letter: StuckLetter, *, kind: str, at: datetime) -> tuple[datetime, str]:
    """Время ухода и как о нём узнали. Из очереди — временем события: начало
    передачи затёрто возвратом, и письмо второй раз уже не уйдёт."""
    how = f"событие платформы «{kind}»"
    if letter.message.status is MessageStatus.QUEUED:
        return at, f"{how} после возврата в очередь"
    return letter.since, how


async def _close_resend(session: AsyncSession, message: MessageModel) -> None:
    """Добивка ушла, хотя её вернули в цепочку: срок повтора на предыдущем письме
    гасится, иначе проход добивок раз в час приходил бы за ушедшей добивкой.
    Следующий шаг цепочки считается уже от неё (`settle.record_sent`). У первого
    письма и ответа предыдущего шага цепочки нет — гасить нечего."""
    if not is_followup(message):
        return
    await session.execute(
        update(MessageModel)
        .where(
            MessageModel.thread_id == message.thread_id,
            MessageModel.step == message.step - 1,
        )
        .values(next_action_at=None)
    )


async def resolve(
    session: AsyncSession,
    letter_id: int,
    outcome: Outcome,
    *,
    author_id: int | None,
    now: datetime | None = None,
) -> Resolution:
    """Решение человека по журналу платформы. Без фиксации — её делает вызывающий."""
    moment = now or datetime.now(UTC)
    letter = await _one(session, letter_id)
    _check(letter, moment)
    if outcome is Outcome.SENT:
        done = await settle.record_sent(
            session,
            letter.message,
            moment=letter.since,
            provider_id=None,
            author_id=author_id,
            witness=_witness(letter, how="человек нашёл письмо в журнале платформы"),
        )
        status: MessageStatus | None = MessageStatus.SENT if done else None
    else:
        status = await _back(session, letter, author_id=author_id, moment=moment)
    if status is None:
        raise ResolveError(
            f"Письмо №{letter_id} секундой раньше вышло из «отправляется» другим путём — "
            "обновите экран: его исход уже записан"
        )
    logger.info("письма: исход письма №%s решён человеком — %s", letter_id, status.value)
    return Resolution(letter=letter, status=status, said=_said(letter, status))


def _check(letter: StuckLetter, moment: datetime) -> None:
    """Решать можно только письмо в «отправляется», которое уже не может быть в пути."""
    message = letter.message
    if message.status is not MessageStatus.SENDING:
        words = _STATUS_WORDS.get(message.status, message.status.value)
        raise ResolveError(
            f"Письмо №{message.id} уже не «отправляется», а «{words}»: его исход известен, "
            "решать нечего"
        )
    if letter.since > moment - STUCK_AFTER:
        raise ResolveError(
            f"Письмо №{message.id} передано почте меньше {STUCK_MINUTES} минут назад — оно "
            "может быть ещё в пути, и платформа может сообщить о нём сама. Решать его исход "
            f"руками — спустя {STUCK_MINUTES} минут после передачи"
        )


async def _back(
    session: AsyncSession, letter: StuckLetter, *, author_id: int | None, moment: datetime
) -> MessageStatus | None:
    """«Вернуть в очередь»: письмо снова ждёт отправки — тем путём, каким уходит его вид.

    Первое письмо ждёт в очереди экрана писем, ответ — в карточке переписки,
    откуда его отправляют повтором. Добивку отправляет проход добивок
    (`followups.py`): с ящика переписки и в её ветку, а в общей очереди её нет
    (`mailbox.py`). Поэтому у добивки назад возвращается и срок — на предыдущем
    письме цепочки, и проход заберёт её в ближайшую минуту. Цепочка кончилась,
    пока письмо висело (адресат ответил, отписался, прежнее письмо не дошло), —
    добивка не пойдёт вовсе.
    """
    message = letter.message
    previous = await alive_link(session, message) if is_followup(message) else None
    status = (
        MessageStatus.STOPPED if is_followup(message) and previous is None else MessageStatus.QUEUED
    )
    # Ящик и `Message-ID` попытки остаются в строке: если письмо всё же ушло,
    # событие платформы запишет его ушедшим с ними — с них идут добивка
    # и ветка переписки. Повтор берёт свои при захвате (`Sending._claim`).
    if not await settle.leave(session, message, was=MessageStatus.SENDING, status=status):
        return None
    if previous is not None:
        previous.next_action_at = moment
    stage = await settle.stage_of(session, message)
    await AccessRepository(session).record(
        AuditAction.USER_UPDATED,
        author_id=author_id,
        target=f"message:{message.id}",
        details={
            "действие": "исход неизвестен — письмо не нашлось в журнале платформы",
            settle.host_key(stage): letter.host,
            "кому": letter.email,
            "письмо": letter.what,
            "стало": _STATUS_WORDS[status],
        },
        stage=stage,
    )
    return status


def is_followup(message: MessageModel) -> bool:
    return FIRST_STEP < message.step < MAX_STEPS


async def alive_link(session: AsyncSession, message: MessageModel) -> MessageModel | None:
    """Предыдущее письмо цепочки, если цепочка жива: ушло, не отбилось, переписка
    не кончилась ответом или отпиской. Проход добивок берёт срок с него."""
    if message.thread_id is None:
        return None
    found: MessageModel | None = await session.scalar(
        select(MessageModel)
        .join(ThreadModel, ThreadModel.id == MessageModel.thread_id)
        .where(
            MessageModel.thread_id == message.thread_id,
            MessageModel.step == message.step - 1,
            MessageModel.status.in_(CHAINABLE),
            ThreadModel.status == ThreadStatus.OPEN,
        )
        .order_by(MessageModel.id)
        .limit(1)
    )
    return found


#: Письма вне цепочки со своим путём: шаг → что с письмом, вернувшимся в очередь.
_OWN_PATH = {
    RECHECK_STEP: (
        "перезапрос цены не ушёл и ждёт: отправить его снова можно кнопкой «Перезапросить "
        "цену» на карточке донора — с ящика переписки и веткой к письму донора"
    ),
    # Письмо на адрес из ответа рекламодателя (16.11.2026) уходит само — своим проходом.
    REDIRECT_STEP: (
        "письмо на адрес из ответа не ушло и ждёт: его снова отправит проход переадресации"
    ),
    # Письма лиду рекламодателя без человека (`replies/lead_park.py`) — тоже своим проходом.
    CLARIFY_STEP: "уточнение предложения не ушло и ждёт: его снова отправит проход писем лиду",
    REMINDER_STEP: "напоминание по таймеру не ушло и ждёт: его снова отправит проход писем лиду",
    EMPTY_ASK_STEP: "переспрос пустого ответа не ушёл и ждёт: его снова отправит проход писем лиду",
}


def _said(letter: StuckLetter, status: MessageStatus) -> str:
    """Что стало с письмом — словами для экрана."""
    if status is MessageStatus.SENT:
        return "отмечено ушедшим — сроки добивок идут от начала передачи"
    if status is MessageStatus.STOPPED:
        return (
            "добивка не пойдёт: цепочка кончилась, пока письмо висело — адресат ответил, "
            "отписался или прежнее письмо не дошло"
        )
    if is_followup(letter.message):
        return "добивка вернулась в цепочку и уйдёт с ближайшим проходом добивок, с того же ящика"
    if letter.message.step in _OWN_PATH:
        return _OWN_PATH[letter.message.step]
    if letter.message.step >= ANSWER_STEP:
        return (
            "ответ не ушёл и ждёт: отправить его снова можно из карточки переписки — "
            "с ящика переписки и веткой к письму собеседника"
        )
    return "письмо вернулось в очередь — отправить его можно отсюда же"
