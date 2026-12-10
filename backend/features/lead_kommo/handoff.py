"""Лид рекламодателя в Kommo: сделка через шлюз агентства, когда лид взяли в работу.

До 07.12.2026 взятый лид уходил только вебхуком на настраиваемый адрес (`lead_handoff.py`), а отдел
продаж работает в Kommo. Теперь «Взять в работу» (`POST /replies/{id}/lead`) заводит и
сделку — тем же шлюзом агентства, что лиды продаж (`sales/kommo_gateway.py`): учётка, воронка, этап и
источник — шлюза продаж (воронка — как у лидов аутрича), тег — свой (`OUTREACH_LEAD_KOMMO_TAG`);
по тегу Kommo своим правилом ставит ответственного — поля ответственного шлюз не принимает.

**Одна сделка на переписку** (`lead_kommo`, ключ — переписка). Строка заводится в той же транзакции,
что «взять в работу», задача очереди продаж (`worker-sales`: сеть и учётка Kommo там) ставится после
коммита. Второе «взять» в той же переписке и повтор задачи вторую сделку не заведут: защиты от дублей
у шлюза нет, и дубль сделки в Kommo не отзывается. Новое письмо лида в сделку не ложится — примечаний к
заведённой сделке у шлюза нет; ссылка на переписку есть в первом примечании.

**Исходы — по классу отказа клиента (`sales/kommo_types.py`), как у продаж (`sales/handoff_kommo.py`).**
Шлюз не ответил — `retry`: проход по расписанию повторит (`due`, `jobs.retry_pass`).
Запрос ушёл, а ответ потерян, 5xx или ответ без номера — `unconfirmed`: сделка могла создаться, повтора
вслепую нет, проверяет человек. Отказ ключа, формы, настройки — `failed`: повтор не поможет, но «Передать
в CRM ещё раз» после починки — новая попытка. Тег не задан — строки нет вовсе: в Kommo не уходит.
Смена состояния на отказ — тревога владельцу с пометкой, что делать (`ops/alarms.py`); тот же отказ на
каждом круге тревогу не повторяет. Ключа нет ни в словах, ни в журнале — их чистит шлюз.

**Захват.** Задача берёт строку (`claimed_at`); вторая задача на ту же строку ждёт, пока захват не
устареет (`HANDOFF_CLAIM_SEC` продаж).
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from enum import StrEnum

from sqlalchemy import or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import outreach as cfg
from backend.config import sales as sales_cfg
from backend.features.core.models.lead_kommo import LeadKommoModel
from backend.features.core.models.outreach import ReplyModel
from backend.features.ops.alarms import Concern, cause, marked, no_cause
from backend.features.replies import lead_handoff
from backend.features.sales.handoff_text import dialog_link
from backend.features.sales.kommo import KommoClient
from backend.features.sales.kommo_types import (
    KommoError,
    KommoFormatError,
    KommoUnavailableError,
    KommoUnconfirmedError,
    NewLead,
)

logger = logging.getLogger(__name__)

Alert = Callable[[str], Awaitable[bool]]

#: Сколько строк проход берёт за круг: лидов в день немного.
PASS_LIMIT = 50
#: Сколько знаков письма уходит в примечание — как у передачи продаж (`handoff_text.TEXT_LIMIT`).
TEXT_LIMIT = 3000


class State(StrEnum):
    """Что с записью лида в Kommo (шапка `models/lead_kommo.py`)."""

    PENDING = "pending"
    RETRY = "retry"
    UNCONFIRMED = "unconfirmed"
    FAILED = "failed"
    DONE = "done"


#: Задаче есть что делать.
WORK = (State.PENDING.value, State.RETRY.value)

#: Пометки тревог (`ops/alarms.py`): что за отказ и что делать человеку.
REFUSALS: dict[State, Concern] = {
    State.RETRY: no_cause("запись повторяется сама, и лид не теряется"),
    State.UNCONFIRMED: cause(
        "неизвестно, завелась ли сделка, а повтор вслепую задвоил бы её",
        "проверить в Kommo, есть ли сделка",
    ),
    State.FAILED: cause(
        "сделка не заведена, а повтор отказ не чинит",
        "проверить ключ шлюза и настройки Kommo, затем «Передать в CRM ещё раз»",
    ),
}
RECOVERED = no_cause("шлюз снова отвечает, и сделка заведена")


class LeadKommoBusyError(RuntimeError):
    """Строку держит другая задача — очередь повторит эту позже."""


class LeadKommoGoneError(LookupError):
    """Строки нет (переписку удалили) — делать нечего, повтор не поможет."""

    permanent = True


def enabled() -> bool:
    """Уходят ли лиды в Kommo: тег задан (`OUTREACH_LEAD_KOMMO_TAG`)."""
    return bool(cfg.LEAD_KOMMO_TAG)


async def start(
    session: AsyncSession, reply: ReplyModel, *, by: str, now: datetime
) -> LeadKommoModel | None:
    """Завести строку передачи на переписку ответа — если Kommo для лидов включён. Строка уже есть —
    она и возвращается: вторая сделка не заводится. Не коммитит: коммит — у «взять в работу», задачу
    ставит вызывающий после него (`queue`)."""
    if not enabled() or reply.thread_id is None:
        return None
    await session.execute(
        insert(LeadKommoModel)
        .values(
            reply_id=reply.id,
            thread_id=reply.thread_id,
            state=State.PENDING.value,
            attempts=0,
            started_by=by[:128],
            due_at=now + timedelta(seconds=sales_cfg.HANDOFF_RETRY_SEC),
        )
        .on_conflict_do_nothing(constraint="uq_lead_kommo_thread")
    )
    return await of_thread(session, reply.thread_id)


async def of_thread(session: AsyncSession, thread_id: int) -> LeadKommoModel | None:
    """Строка передачи переписки, если она есть."""
    found: LeadKommoModel | None = await session.scalar(
        select(LeadKommoModel)
        .where(LeadKommoModel.thread_id == thread_id)
        .execution_options(populate_existing=True)
    )
    return found


def again(row: LeadKommoModel, *, now: datetime) -> bool:
    """«Передать в CRM ещё раз»: отказ или повтор — снова в работу. Сделка есть или запись не
    подтверждена — нет: вторая сделка в Kommo не отзывается. Ждёт задачи — работа уже есть."""
    if row.state in (State.FAILED.value, State.RETRY.value):
        row.state, row.claimed_at = State.PENDING.value, None
    if row.state != State.PENDING.value:
        return False
    row.due_at = now + timedelta(seconds=sales_cfg.HANDOFF_RETRY_SEC)
    return True


async def due(session: AsyncSession, *, now: datetime, limit: int = PASS_LIMIT) -> list[int]:
    """Строки, которым пора: шлюз не ответил или задача потерялась. Срок взятых сдвигается сразу —
    следующий круг их не возьмёт, пока поставленная задача не отработала. Коммитит."""
    if not enabled():
        return []
    stale = now - timedelta(seconds=sales_cfg.HANDOFF_CLAIM_SEC)
    ids = list(
        await session.scalars(
            select(LeadKommoModel.id)
            .where(
                LeadKommoModel.state.in_(WORK),
                LeadKommoModel.due_at <= now,
                or_(LeadKommoModel.claimed_at.is_(None), LeadKommoModel.claimed_at < stale),
            )
            .order_by(LeadKommoModel.due_at)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
    )
    if ids:
        await session.execute(
            update(LeadKommoModel)
            .where(LeadKommoModel.id.in_(ids))
            .values(due_at=now + timedelta(seconds=sales_cfg.HANDOFF_RETRY_SEC))
        )
    await session.commit()
    return ids


async def process(
    session: AsyncSession,
    row_id: int,
    kommo: KommoClient,
    alert: Alert,
    *,
    now: datetime | None = None,
) -> dict[str, object]:
    """Задача: сделка через шлюз. Отказ шлюза — состояние и тревога, а не исключение; исключение —
    чужой сбой (база, ошибка кода): захват снимается, очередь повторит задачу. Коммитит."""
    at = now or datetime.now(UTC)
    row = await _claim(session, row_id, at)
    try:
        if row.state in WORK:
            await _write(session, row, kommo, alert, State(row.state), at)
        row.claimed_at = None
        await session.commit()
    except Exception:
        await _release_after_failure(session, row_id)
        raise
    return {"lead_kommo": row_id, "state": row.state, "kommo_lead_id": row.kommo_lead_id}


async def _write(
    session: AsyncSession,
    row: LeadKommoModel,
    kommo: KommoClient,
    alert: Alert,
    before: State,
    at: datetime,
) -> None:
    """Сделка по карточке лида; номер — в строку сразу. Отказ — состояние и тревога при смене."""
    lead = await new_lead(session, row)
    if lead is None:
        _refused(
            row, State.FAILED, "ответ больше не лид (в отказе или не ответ человека) — не передаём"
        )
        return
    row.attempts += 1
    try:
        created = await kommo.create_complex_lead(lead)
    except KommoError as exc:
        state = _refusal_state(exc)
        _refused(row, state, f"Kommo: {exc}")
        logger.warning(
            "лиды: Kommo не принял лид рекламодателя",
            extra={"lead_kommo": row.id, "thread_id": row.thread_id, "state": state.value},
        )
        if state is not before:
            await alert(marked(f"{headline(row)}: {_alert_words(state, exc)}", REFUSALS[state]))
        return
    row.kommo_lead_id, row.state, row.done_at = created.id, State.DONE.value, at
    row.due_at, row.last_error = None, None
    logger.info(
        "лиды: сделка в Kommo заведена", extra={"lead_kommo": row.id, "kommo_lead_id": created.id}
    )
    if before is State.RETRY:
        await alert(
            marked(
                f"{headline(row)}: сделка заведена после повтора, попыток — {row.attempts}",
                RECOVERED,
            )
        )


async def new_lead(session: AsyncSession, row: LeadKommoModel) -> NewLead | None:
    """Что уходит в Kommo: контакт (почта и имя из письма), сайт рекламодателя и примечание.
    Ответ в отказе или не ответ человека — `None`: карточки лида у него нет (`lead_handoff`)."""
    card = await lead_handoff.lead_card(session, row.reply_id)
    reply = await session.get(ReplyModel, row.reply_id)
    if card is None or reply is None or not card.from_email.strip():
        return None
    name = (reply.from_name or "").strip()
    return NewLead(
        email=card.from_email.strip(),
        site=card.advertiser,
        hypothesis="",
        name=name,
        note=note(card, name=name, at=reply.created_at, thread_id=row.thread_id),
    )


def note(card: lead_handoff.LeadCard, *, name: str, at: datetime | None, thread_id: int) -> str:
    """Первое примечание сделки: письмо как пришло (с цитатой нашего), что предлагали, ссылка."""
    when = f" — {at.astimezone(UTC):%d.%m.%Y %H:%M} UTC" if at else ""
    lines = [
        f"Ответ рекламодателя из рассылки{when}",
        f"Кто написал: {name + ' ' if name else ''}<{card.from_email}>",
        f"Тема: {card.subject or '—'}",
        "",
        card.text[:TEXT_LIMIT] or "(текста ответа нет)",
        "",
    ]
    if card.donor_host or card.page_url:
        offer = f"Что предлагали: размещение на {card.donor_host or '—'}"
        offer += f", страница {card.page_url}" if card.page_url else ""
        offer += f", анкор «{card.anchor}»" if card.anchor else ""
        lines.append(offer)
    lines += [f"Кампания: {card.campaign}", f"Диалог в сервисе: {dialog_link(thread_id)}"]
    return "\n".join(lines)


def headline(row: LeadKommoModel) -> str:
    """Начало тревоги: номера, а не адрес лида — чат эксплуатации не место для них."""
    return f"рекламодатели: лид диалога №{row.thread_id} в Kommo"


def said(row: LeadKommoModel) -> str:
    """Что с Kommo — словами для экрана: сделка, ожидание, повтор или отказ."""
    if row.state == State.DONE.value:
        return f"сделка №{row.kommo_lead_id}" if row.kommo_lead_id else "сделка заведена"
    if row.state == State.PENDING.value:
        return "запись ждёт задачи"
    if row.state == State.RETRY.value:
        every = sales_cfg.HANDOFF_RETRY_SEC // 60
        return f"шлюз не ответил — повторяем каждые {every} мин"
    if row.state == State.UNCONFIRMED.value:
        return "запись не подтверждена — проверить в Kommo руками, есть ли сделка"
    return (
        f"отказ: {(row.last_error or 'причина — в тревоге эксплуатации').removeprefix('Kommo: ')}"
    )


def _refused(row: LeadKommoModel, state: State, words: str) -> None:
    row.state, row.last_error = state.value, words
    if state is not State.RETRY:
        row.due_at = None


def _refusal_state(exc: KommoError) -> State:
    """Класс отказа клиента → состояние. Потерянный ответ и ответ без номера — сделка могла
    создаться, а поиска у шлюза нет: `unconfirmed`, как у продаж (`handoff_kommo._after_lost_answer`)."""
    if isinstance(exc, KommoUnavailableError):
        return State.RETRY
    if isinstance(exc, (KommoUnconfirmedError, KommoFormatError)):
        return State.UNCONFIRMED
    return State.FAILED


def _alert_words(state: State, exc: KommoError) -> str:
    if state is State.RETRY:
        every = sales_cfg.HANDOFF_RETRY_SEC // 60
        return f"шлюз не ответил — {exc}; повторяем каждые {every} мин"
    if state is State.UNCONFIRMED:
        return f"запись не подтверждена — {exc}; проверить в Kommo руками, автоповтора нет"
    return f"Kommo отказал — {exc}"


async def _claim(session: AsyncSession, row_id: int, now: datetime) -> LeadKommoModel:
    """Захватить строку. Занята живой задачей — `LeadKommoBusyError`; нет — `LeadKommoGoneError`."""
    stale = now - timedelta(seconds=sales_cfg.HANDOFF_CLAIM_SEC)
    taken = await session.scalar(
        update(LeadKommoModel)
        .where(
            LeadKommoModel.id == row_id,
            or_(LeadKommoModel.claimed_at.is_(None), LeadKommoModel.claimed_at < stale),
        )
        .values(claimed_at=now)
        .returning(LeadKommoModel.id)
    )
    await session.commit()
    row = await session.get(LeadKommoModel, row_id, populate_existing=True)
    if row is None:
        raise LeadKommoGoneError(f"строки лида в Kommo №{row_id} нет — делать нечего")
    if taken is None:
        raise LeadKommoBusyError(f"строку лида в Kommo №{row_id} держит другая задача — позже")
    return row


async def _release_after_failure(session: AsyncSession, row_id: int) -> None:
    """Снять захват после чужого сбоя; не вышло — строка в журнал, исходная причина всё равно
    поднимается выше, а захват истечёт сам."""
    try:
        if session.in_transaction():
            await session.rollback()
        await session.execute(
            update(LeadKommoModel).where(LeadKommoModel.id == row_id).values(claimed_at=None)
        )
        await session.commit()
    except SQLAlchemyError as exc:
        logger.error(  # noqa: TRY400 — исходную трассировку поднимет вызывающий
            "лиды: захват строки Kommo не снят — истечёт сам",
            extra={"lead_kommo": row_id, "error": str(exc)},
        )
