"""С какого ящика уходит письмо: первое — с любого свободного, письмо переписки — только со своего.

**Первое письмо уходит с ящика этапа, у которого больше остаток на сегодня**
(`outreach/senders.pick`). Ящик выбирается в момент отправки, а не при сборке:
очередь общая, и вставший ящик не должен блокировать свою часть.

**Добивка и ответ — письма переписки — уходят только с ящика своей переписки
и только своим путём:** добивка — проходом добивок (`followups.py`), ответ —
из карточки переписки (`answers.py`). Ящик называет сам путь, и он же кладёт
письмо в ветку переписки (`In-Reply-To`). Без названного ящика письмо
переписки не уходит вовсе (находка ревью 07.10.2026): добивка и ответ,
которые отказ почты вернул «в очередь», попадали в общую очередь этапа,
их брала пачка «Отправить очередь», и уходили они с любого свободного
ящика — первым письмом вне своей переписки, с чужого домена и без ветки.

**Ящик переписки не пишет — письмо ждёт его, а не уходит с другого.** Второй
голос в начатом разговоре хуже паузы: для почты это подмена отправителя,
для собеседника — незнакомец, не читавший первого письма.

Отказ здесь — значение, а не исключение: отказы отправки живут в
`sending.py`, который этот модуль и зовёт, — он и превращает их в свои.

**Карточка переписки говорит то же, что отказ** (`thread_mail`): ящик
переписки, пишет ли он и когда следующая добивка. До 07.10.2026 причина
ожидания жила только в журнале прохода добивок: человек видел, что добивка
не ушла, но не видел почему, пока не нажимал «Ответить» и не получал отказ.

**Домен ящика на паузе — письма переписки тоже ждут** (`sending_domains`,
решение 08.10.2026). Пауза домена ставится за репутацию — жалоба, блок-лист, —
а добивка с такого домена — то же холодное письмо и тот же удар по нему.
До 08.10.2026 пауза держала только первые письма (`limits.screen`).

**Ящики на паузе автоотправки первое письмо не берут** (`resting`, автоотправка продаж,
`sales/autosend.py`): между первыми письмами ящика по расписанию — пауза поверх капа, разгона
и лимитов домена. Довод — переменной контекста вокруг `Sending.send`, а не параметром
отправки: путь письма у автоотправки тот же, что у пачки и кнопки. Вне `resting` множество
пусто, и выбор прежний.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import outreach as cfg
from backend.features.core.domain import MessageStatus, SenderStatus, Stage
from backend.features.core.models.outreach import (
    MessageModel,
    SenderModel,
    SendingDomainModel,
)
from backend.features.letters.chain import (
    ANSWER_STEP,
    CHAINABLE,
    FIRST_STEP,
    LEAD_LETTER_STEPS,
    MAX_STEPS,
    RECHECK_STEP,
    REDIRECT_STEP,
    kind_of,
)
from backend.features.outreach import health, limits
from backend.features.outreach import senders as sender_rules
from backend.features.outreach.repository import OutreachRepository

#: Письмо ушло к почте — и получило ящик (`Sending._claim` пишет его вместе
#: с «отправляется»). Пустой ящик у такого письма значит, что ящик удалили.
_WENT = (MessageStatus.SENDING, MessageStatus.SENT, MessageStatus.DELIVERED, MessageStatus.BOUNCED)

#: Ящики, которых выбор первого письма сейчас не берёт (`resting`). Пусто — выбор прежний.
_RESTING: ContextVar[frozenset[int]] = ContextVar("mailbox_resting", default=frozenset())
#: Почему писать некому, когда годные ящики есть, но все — на паузе автоотправки.
RESTING = "свободные ящики на паузе между письмами автоотправки"
#: Почему писать некому, когда у этапа нет ни одного включённого ящика: выключенный ящик
#: завтра сам не включится, и обещать, что лимит откроется, нечем.
SILENT = "ящиков, которые пишут, нет: все выключены или на паузе"
#: Хвост отказа, когда годные ящики выбрали дневной лимит: завтра он откроется. По нему пачка
#: (`batch.py`) знает, что нажать её снова можно завтра.
TOMORROW = " — завтра лимит откроется заново"


@contextmanager
def resting(boxes: Collection[int]) -> Iterator[None]:
    """Внутри блока выбор ящика первого письма (`choose`) не берёт ящики `boxes`."""
    token = _RESTING.set(frozenset(boxes))
    try:
        yield
    finally:
        _RESTING.reset(token)


@dataclass(frozen=True, slots=True)
class Choice:
    """Ящик письма — или почему его нет, словами для экрана."""

    sender: SenderModel | None
    refusal: str = ""
    #: Отказ пути, а не ящика: письмо переписки пришло без ящика переписки —
    #: из общей очереди, а не своим путём.
    wrong_path: bool = False


async def choose(
    session: AsyncSession,
    message: MessageModel,
    *,
    stage: Stage,
    thread_sender_id: int | None,
    now: datetime,
) -> Choice:
    """Ящик для письма. `thread_sender_id` — ящик переписки, названный её путём."""
    if thread_sender_id is not None:
        return await _thread_box(session, thread_sender_id)
    if message.step == FIRST_STEP:
        return await _free_box(session, stage, now)
    return Choice(sender=None, refusal=_own_path_only(message), wrong_path=True)


async def _free_box(session: AsyncSession, stage: Stage, now: datetime) -> Choice:
    """Ящик этапа с наибольшим остатком на сегодня. Остаток считают первые
    письма: у добивок свой часовой лейн, и класть их в тот же кап значит
    на каждую цепочку недосчитаться нового адресата.

    До выбора — лимиты домена и направления (`outreach/limits.py`): отсеянный
    ящик в выбор не идёт, а причина отсева становится словами отказа. Ящики на паузе
    автоотправки (`resting`) — тоже не идут; годные есть, но все на паузе — так и сказано."""
    rows = await session.execute(select(SenderModel).order_by(SenderModel.id))
    sent = await OutreachRepository(session).sent_today(now=now, first_only=True)
    screened = limits.screen(
        rows.scalars().all(),
        stage=stage,
        sent_today=sent,
        domains=await limits.sending_domains(session),
        direction_limit=cfg.direction_limit(stage.value),
        now=now,
        cuts=await health.cuts(session, stage, now),
        direction_unread=cfg.direction_unread(stage.value),
    )
    rest = _RESTING.get()
    awake = [box for box in screened.fit if box.id not in rest]
    spot = sender_rules.pick(awake, sent_today=sent, stage=stage, now=now)
    if spot is None:
        if rest and sender_rules.pick(screened.fit, sent_today=sent, stage=stage, now=now):
            return Choice(sender=None, refusal=f"Сейчас писать некому: {RESTING}")
        return Choice(sender=None, refusal=_nobody(screened, now))
    return Choice(sender=spot.sender)


def _nobody(screened: limits.Screened, now: datetime) -> str:
    """Почему сегодня писать некому — словами отказа: и годные ящики, выбравшие дневной лимит
    (`spent_words`), и отсеянные лимитами. Прежде отказ называл только отсеянных: ящик с лимитом,
    сниженным на сутки, выглядел единственной причиной, а остальные выбрали ступень разгона
    (проверка на проде 22.10.2026). «Завтра лимит откроется» — только когда годные ящики есть
    и выбрали дневной лимит: у этапа без единого включённого ящика (ни годного, ни отсеянного
    лимитами) обещание было бы неправдой."""
    spent = spent_words(screened.fit, now)
    why = "; ".join(part for part in (spent, screened.why()) if part) or SILENT
    tomorrow = TOMORROW if spent else ""
    return f"Сегодня писать некому: {why}. Письмо остаётся в очереди{tomorrow}"


def spent_words(boxes: Sequence[SenderModel], now: datetime) -> str | None:
    """Годные ящики, выбравшие сегодня дневной лимит, — по ступеням: «3 ящика выбрали дневной
    лимит разгона — 5 писем на ящик». Ступень разгона названа: без неё «5 из 5» у ящика с капом
    20 читалось как поломка, а это рост объёма нового ящика (`senders.warmup_state`); «на ящик» —
    иначе «5 писем» у трёх ящиков читалось как пять на всех. Годный ящик здесь — без остатка:
    зовут, когда выбор ящика никого не нашёл, — и отправка, и перезапрос цены
    (`recheck_target._nobody`)."""
    steps = Counter(
        (state.allowance, state.finished)
        for state in (sender_rules.warmup_state(box, now=now) for box in boxes)
    )
    parts = [
        f"{count} {_word(count, 'ящик', 'ящика', 'ящиков')} {_word(count, 'выбрал', 'выбрали', 'выбрали')}"
        f" дневной лимит{'' if finished else ' разгона'}"
        f" — {allowance} {_word(allowance, 'письмо', 'письма', 'писем')}"
        f"{' на ящик' if count > 1 else ''}"
        for (allowance, finished), count in steps.items()
    ]
    return "; ".join(parts) or None


def _word(count: int, one: str, few: str, many: str) -> str:
    """Слово при числе: 1 ящик, 3 ящика, 5 ящиков."""
    if count % 10 == 1 and count % 100 != 11:
        return one
    return few if count % 10 in (2, 3, 4) and count % 100 not in (12, 13, 14) else many


async def _thread_box(session: AsyncSession, sender_id: int) -> Choice:
    """Ящик, который ведёт переписку. Не пишет — письмо ждёт его."""
    sender = await session.get(SenderModel, sender_id)
    silence = await silence_of(session, sender, gone=f"№{sender_id}")
    if silence is not None:
        return Choice(sender=None, refusal=silence)
    return Choice(sender=sender)


async def silence_of(session: AsyncSession, sender: SenderModel | None, *, gone: str) -> str | None:
    """Почему ящик переписки не пишет — словами отказа; `None` — пишет.
    `gone` — как назвать ящик, которого нет: номером или «первого письма».
    Ящик пишет, а его домен на паузе — тоже не пишет (`silence_words`).

    Одни слова на отправку, на карточку переписки (`thread_mail`) и на тревогу
    сторожа почты «ящик выбыл» (`ops/mail_watch.py`): в карточке человек читает
    ровно то, что скажет отказ, если нажать «Ответить».
    """
    row = (
        None
        if sender is None
        else await session.scalar(
            select(SendingDomainModel).where(SendingDomainModel.domain == sender.domain)
        )
    )
    return silence_words(sender, row, gone=gone)


def silence_words(
    sender: SenderModel | None, domain: SendingDomainModel | None, *, gone: str
) -> str | None:
    """То же правило без базы: ящик и строка его домена рассылки уже прочитаны.

    Им пользуется и список перезапросов цены (`recheck_target.py`): длинный список переписок
    одним чтением ящиков, а слова — те же, что у отправки и карточки переписки.
    Домен — только пауза, а не выдержка и не чужое направление (их судит фильтр первых
    писем, `limits.screen`): выдержка — у домена без писем, переписок на нём нет, а запись
    домена за другим этапом не отбирает у начатых разговоров их ящик.
    """
    if sender is None:
        return (
            f"Ящика {gone} нет: им начата переписка, а его удалили. "
            "С другого ящика письмо переписки не уйдёт — оно ждёт"
        )
    if not sender.enabled or sender.status is SenderStatus.PAUSED:
        return (
            f"Ящик {sender.email} сейчас не пишет ({_why_silent(sender)}), а переписку "
            "ведёт он. С другого ящика письмо не уйдёт — оно ждёт, пока ящик не включат "
            "на экране «Домены рассылки»"
        )
    if domain is None or domain.paused_at is None:
        return None
    return (
        f"Домен {domain.domain} на паузе ({domain.pause_reason or 'без причины'}), а переписку "
        f"ведёт ящик {sender.email} на нём. С другого ящика письмо не уйдёт — оно ждёт, "
        "пока домен не снимут с паузы (outreach sending-domain --resume)"
    )


@dataclass(frozen=True, slots=True)
class ThreadMail:
    """Чем переписка пишет дальше — для её карточки."""

    #: Адрес ящика переписки; пусто — ящик удалили.
    mailbox: str | None
    #: Почему письма переписки ждут — словами отказа; пусто — ящик пишет.
    waiting: str | None
    #: Шаг и срок следующей добивки. Пусто — добивки не будет: цепочка
    #: кончилась, собеседник ответил или исход письма ещё неизвестен.
    next_step: int | None = None
    next_at: datetime | None = None


async def thread_mail(session: AsyncSession, messages: Sequence[MessageModel]) -> ThreadMail | None:
    """Ящик переписки и её следующая добивка. `None` — первое письмо ещё
    не уходило: ящик выберется в момент отправки (`_free_box`).

    Ящик переписки — тот, с которого ушло первое письмо: им же уходят ответ
    (`answers.thread_sender`) и добивки (`followups.py`).
    """
    first = _first_gone(messages)
    if first is None:
        return None
    sender = await _box_of(session, first)
    next_step, next_at = _next_followup(messages)
    return ThreadMail(
        mailbox=sender.email if sender is not None else None,
        waiting=await silence_of(session, sender, gone="первого письма"),
        next_step=next_step,
        next_at=next_at,
    )


def _first_gone(messages: Sequence[MessageModel]) -> MessageModel | None:
    """Первое письмо переписки, ушедшее к почте; `None` — ещё не уходило."""
    return next((m for m in messages if m.step == FIRST_STEP and m.status in _WENT), None)


async def _box_of(session: AsyncSession, letter: MessageModel) -> SenderModel | None:
    """Ящик, с которого ушло письмо; `None` — ящик удалили, и номер ушёл из письма."""
    if letter.sender_id is None:
        return None
    return await session.get(SenderModel, letter.sender_id)


def _next_followup(messages: Sequence[MessageModel]) -> tuple[int | None, datetime | None]:
    """Шаг и срок следующей добивки — по тем же условиям, что у захвата
    прохода (`followups.Chain.claim`): иначе карточка обещала бы добивку,
    которую проход не возьмёт."""
    due = [m for m in messages if _claimable(m)]
    if not due:
        return None, None
    last = max(due, key=lambda m: m.step)
    return last.step + 1, last.next_action_at


def _claimable(message: MessageModel) -> bool:
    """Срок письма возьмёт проход добивок: условия захвата `Chain.claim`."""
    return (
        message.next_action_at is not None
        and message.status in CHAINABLE
        and message.step < MAX_STEPS - 1
    )


def _why_silent(sender: SenderModel) -> str:
    state = "выключен" if not sender.enabled else "на паузе"
    return f"{state}: {sender.pause_reason}" if sender.pause_reason else state


def _own_path_only(message: MessageModel) -> str:
    """Чьим путём уходит письмо переписки — словами отказа общей очереди."""
    what = kind_of(message.step)
    if message.step == RECHECK_STEP:
        path = "кнопкой «Перезапросить цену» — с ящика переписки и веткой к письму донора"
    elif message.step == REDIRECT_STEP:
        path = "проходом переадресации — с ящика переписки, в рабочие часы получателя"
    elif message.step in LEAD_LETTER_STEPS:
        path = "проходом писем лиду — с ящика переписки, веткой к ответу лида, в его рабочие часы"
    elif message.step >= ANSWER_STEP:
        path = "из карточки переписки — с её ящика и веткой к письму собеседника"
    else:
        path = "проходом добивок — с ящика своей переписки и в её ветку"
    return (
        f"Письмо №{message.id} — {what}: оно уходит только своим путём, {path}. "
        "Из очереди писем его не отправить: с любого свободного ящика оно ушло бы "
        "первым письмом вне своей переписки"
    )
