"""Лид рекламодателя в Kommo: сделка через шлюз агентства, когда лид взяли в работу.

До 07.12.2026 взятый лид уходил только вебхуком на настраиваемый адрес (`lead_handoff.py`), а отдел
продаж работает в Kommo. Теперь «Взять в работу» (`POST /replies/{id}/lead`) заводит и
сделку — тем же шлюзом агентства, что лиды продаж (`sales/kommo_gateway.py`): учётка, воронка, этап и
источник — шлюза продаж (воронка — как у лидов аутрича), тег — свой (`OUTREACH_LEAD_KOMMO_TAG`);
по тегу Kommo своим правилом ставит ответственного — поля ответственного шлюз не принимает.

**Одна сделка на лида.** Переписка сохраняет сделку при смене адреса. В новом диалоге того же
рекламодателя повторный адрес использует первую передачу. Строка заводится в той же транзакции,
что «взять в работу», задача очереди продаж (`worker-sales`: сеть и учётка Kommo там) ставится после
коммита. Второе «взять» в той же переписке и повтор задачи вторую сделку не заведут: защиты от дублей
у шлюза нет, и дубль сделки в Kommo не отзывается. Новое письмо лида в сделку не ложится — примечаний к
заведённой сделке у шлюза нет; ссылка на переписку есть в первом примечании.

**До обращения к шлюзу** перечитываем строку под блокировкой. Одной транзакцией фиксируем
номер попытки, время захвата, `unconfirmed` и тревогу для ручной сверки в `last_error`.
При откате этой транзакции шлюз ещё не вызван. Обрыв до ответа или откат результата сохраняет
тревогу и запрет повтора, даже когда срок захвата истёк. Успех снимает тревогу той же
транзакцией, которая записывает номер сделки. Во время вызова шлюза транзакция базы закрыта.

**Исходы** определяются договором клиента (`sales/kommo_types.py`). Подтверждённая временная
недоставка допускает повтор по расписанию. Явный отказ требует исправления и ручного повтора.
Потерянный ответ и неизвестный исход оставляют `unconfirmed` и тревогу. Уведомление об исходе
отправляем после его фиксации. Повтор задачи и кнопка проверяют одну строку переписки.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from enum import StrEnum

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import outreach as cfg
from backend.config import sales as sales_cfg
from backend.features.core.domain import ReplyKind, Stage
from backend.features.core.models.domain import DomainModel
from backend.features.core.models.lead_kommo import LeadKommoModel
from backend.features.core.models.outreach import CampaignModel, ReplyModel, ThreadModel
from backend.features.ops.alarms import Concern, cause, marked, no_cause
from backend.features.replies import lead_handoff
from backend.features.sales.handoff_text import dialog_link
from backend.features.sales.kommo import KommoClient
from backend.features.sales.kommo_types import (
    KommoError,
    KommoFormatError,
    KommoRefusedError,
    KommoUnavailableError,
    NewLead,
)

from backend.features.sales.kommo_wire import number_of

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


async def _previous_lead(
    session: AsyncSession, thread_id: int, address: str
) -> LeadKommoModel | None:
    """Сериализовать старты разных переписок одного рекламодателя до коммита решения."""
    domain_id = await session.scalar(
        select(DomainModel.id)
        .join(ThreadModel, ThreadModel.domain_id == DomainModel.id)
        .where(ThreadModel.id == thread_id)
        .with_for_update(of=DomainModel, key_share=True)
    )
    current = await of_thread(session, thread_id, lock=True)
    if current is not None or not address or domain_id is None:
        return current
    return await _by_address(session, domain_id, address, lock=True)


async def _by_address(
    session: AsyncSession, domain_id: int, address: str, *, lock: bool
) -> LeadKommoModel | None:
    """Найти первую передачу через взятые адреса связанных диалогов рекламодателя."""
    email = func.lower(func.btrim(ReplyModel.from_email))
    links = (
        select(ThreadModel.id.label("thread_id"), email.label("email"))
        .join(ReplyModel, ReplyModel.thread_id == ThreadModel.id)
        .join(CampaignModel, CampaignModel.id == ThreadModel.campaign_id)
        .outerjoin(LeadKommoModel, LeadKommoModel.thread_id == ThreadModel.id)
        .where(
            ThreadModel.domain_id == domain_id,
            CampaignModel.stage == Stage.ADVERTISERS,
            email != "",
            or_(
                ReplyModel.id == LeadKommoModel.reply_id,
                and_(
                    ReplyModel.kind == ReplyKind.HUMAN,
                    ReplyModel.reviewed_at.is_not(None),
                    ReplyModel.decision.is_(None),
                ),
            ),
        )
        .distinct()
        .cte("lead_addresses")
    )
    connected = (
        select(links.c.thread_id)
        .where(links.c.email == address)
        .cte("connected_threads", recursive=True)
    )
    other = links.alias("other_address")
    # UNION завершает обход даже при повторении адресов в нескольких диалогах.
    connected = connected.union(
        select(other.c.thread_id)
        .select_from(connected)
        .join(links, links.c.thread_id == connected.c.thread_id)
        .join(other, other.c.email == links.c.email)
    )
    query = (
        select(LeadKommoModel)
        .where(LeadKommoModel.thread_id.in_(select(connected.c.thread_id)))
        .order_by(LeadKommoModel.id)
        .limit(1)
        .execution_options(populate_existing=True)
    )
    if lock:
        query = query.with_for_update(of=LeadKommoModel)
    previous: LeadKommoModel | None = await session.scalar(query)
    return previous


async def start(
    session: AsyncSession, reply: ReplyModel, *, by: str, now: datetime
) -> LeadKommoModel | None:
    """Завести строку передачи на переписку ответа — если Kommo для лидов включён. Строка уже есть —
    она и возвращается: вторая сделка не заводится. Не коммитит: коммит — у «взять в работу», задачу
    ставит вызывающий после него (`queue`)."""
    if not enabled() or reply.thread_id is None:
        return None
    address = (reply.from_email or "").strip().lower()
    previous = await _previous_lead(session, reply.thread_id, address)
    if previous is not None:
        return previous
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
    return await of_thread(session, reply.thread_id, lock=True)


async def of_thread(
    session: AsyncSession, thread_id: int, *, lock: bool = False
) -> LeadKommoModel | None:
    """Перед изменением перечитываем строку под блокировкой, включая данные из кэша сессии."""
    query = select(LeadKommoModel).where(LeadKommoModel.thread_id == thread_id)
    if lock:
        query = query.with_for_update()
    found: LeadKommoModel | None = await session.scalar(
        query.execution_options(populate_existing=True)
    )
    if found is not None:
        return found
    return await _taken_in_another_thread(session, thread_id, lock=lock)


async def _taken_in_another_thread(
    session: AsyncSession, thread_id: int, *, lock: bool
) -> LeadKommoModel | None:
    """Показать общую сделку после взятия лида в новой переписке."""
    taken = (
        await session.execute(
            select(ThreadModel.domain_id, ReplyModel.from_email)
            .join(ReplyModel, ReplyModel.thread_id == ThreadModel.id)
            .join(CampaignModel, CampaignModel.id == ThreadModel.campaign_id)
            .where(
                ThreadModel.id == thread_id,
                CampaignModel.stage == Stage.ADVERTISERS,
                ReplyModel.kind == ReplyKind.HUMAN,
                ReplyModel.reviewed_at.is_not(None),
                ReplyModel.decision.is_(None),
                ReplyModel.from_email.is_not(None),
            )
            .order_by(ReplyModel.reviewed_at, ReplyModel.id)
            .limit(1)
        )
    ).first()
    if taken is None:
        return None
    address = (taken.from_email or "").strip().lower()
    if not address:
        return None
    return await _by_address(session, taken.domain_id, address, lock=lock)


async def confirm_checked(
    session: AsyncSession, *, thread_id: int, reply_id: int, deal_id: int
) -> bool:
    """После ручной сверки привязать существующую сделку. Коммитит вызывающий.

    Номер исходного ответа защищает от закрытия чужой передачи в связанном диалоге.
    Пока запрос выполняется, его результат может ещё прийти — менять строку нельзя.
    """
    if number_of(deal_id) is None or deal_id >= 2**63:
        return False
    row = await of_thread(session, thread_id, lock=True)
    if (
        row is None
        or row.reply_id != reply_id
        or row.state != State.UNCONFIRMED.value
        or row.claimed_at is not None
        or row.kommo_lead_id is not None
    ):
        return False
    row.kommo_lead_id = deal_id
    row.state = State.DONE.value
    row.done_at = datetime.now(UTC)
    row.last_error = None
    row.due_at = None
    return True


def again(row: LeadKommoModel, *, now: datetime) -> bool:
    """«Передать в CRM ещё раз»: отказ или повтор — снова в работу. Сделка есть или запись не
    подтверждена — нет: вторая сделка в Kommo не отзывается. Ждёт задачи — работа уже есть."""
    if row.claimed_at is not None or row.kommo_lead_id is not None:
        return False
    if row.state in (State.FAILED.value, State.RETRY.value):
        row.state = State.PENDING.value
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
                LeadKommoModel.kommo_lead_id.is_(None),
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
    """Решение принимаем под блокировкой. Уведомляем об исходе после его фиксации."""
    at = now or datetime.now(UTC)
    notice = None
    try:
        row = await _claim(session, row_id, at)
        if row.state in WORK and row.kommo_lead_id is None:
            notice = await _write(session, row, kommo, State(row.state), at)
            row.claimed_at = None
        result: dict[str, object] = {
            "lead_kommo": row_id,
            "state": row.state,
            "kommo_lead_id": row.kommo_lead_id,
        }
        await session.commit()
    except Exception:
        await session.rollback()
        raise
    if notice is not None:
        text, concern = notice
        await alert(marked(text, concern))
    return result


async def _write(
    session: AsyncSession,
    row: LeadKommoModel,
    kommo: KommoClient,
    before: State,
    at: datetime,
) -> tuple[str, Concern] | None:
    """Фиксируем попытку и тревогу до вызова шлюза. Возвращаем уведомление об исходе."""
    lead = await new_lead(session, row)
    if lead is None:
        _refused(
            row, State.FAILED, "ответ больше не лид (в отказе или не ответ человека) — не передаём"
        )
        return None
    row.attempts += 1
    row.claimed_at = at
    _refused(row, State.UNCONFIRMED, _attempt_alarm(row))
    await session.commit()
    try:
        created = await kommo.create_complex_lead(lead)
        if number_of(created.id) is None or created.id >= 2**63:
            raise KommoFormatError("Некорректный номер сделки")
    except KommoFormatError:
        # Тело чужого ответа может содержать данные лида. Оставляем безопасную тревогу попытки.
        return (
            f"{headline(row)}: ответ шлюза не по форме, запись не подтверждена, автоповтора нет",
            REFUSALS[State.UNCONFIRMED],
        )
    except KommoError as exc:
        state = _refusal_state(exc)
        reason = f"Kommo: {exc}"
        if state is State.UNCONFIRMED:
            reason = _attempt_alarm(row, reason)
        _refused(row, state, reason)
        if state is State.RETRY:
            row.due_at = at + timedelta(seconds=sales_cfg.HANDOFF_RETRY_SEC)
        logger.warning(
            "лиды: Kommo не принял лид рекламодателя",
            extra={"lead_kommo": row.id, "thread_id": row.thread_id, "state": state.value},
        )
        if state is not before:
            return f"{headline(row)}: {_alert_words(state, exc)}", REFUSALS[state]
        return None
    row.kommo_lead_id, row.state, row.done_at = created.id, State.DONE.value, at
    row.due_at, row.last_error = None, None
    logger.info(
        "лиды: сделка в Kommo заведена", extra={"lead_kommo": row.id, "kommo_lead_id": created.id}
    )
    if before is State.RETRY:
        return (
            f"{headline(row)}: сделка заведена после повтора, попыток — {row.attempts}",
            RECOVERED,
        )
    return None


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


def _attempt_alarm(row: LeadKommoModel, detail: str = "") -> str:
    """Тревога одной попытки. До ответа шлюза достаточно номеров диалога и попытки."""
    text = f"{headline(row)} — попытка №{row.attempts}. Запись не подтверждена, автоповтора нет."
    return marked(f"{text} {detail}" if detail else text, REFUSALS[State.UNCONFIRMED])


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
        # На экран допускаем только собственную тревогу без подробностей ошибки шлюза.
        if row.last_error and row.last_error == _attempt_alarm(row):
            return row.last_error
        return "запись не подтверждена — проверить в Kommo руками, есть ли сделка"
    return (
        f"отказ: {(row.last_error or 'причина — в тревоге эксплуатации').removeprefix('Kommo: ')}"
    )


def _refused(row: LeadKommoModel, state: State, words: str) -> None:
    row.state, row.last_error = state.value, words
    if state is not State.RETRY:
        row.due_at = None


def _refusal_state(exc: KommoError) -> State:
    """Повтор разрешён только при известной недоставке или явном отказе клиента."""
    if isinstance(exc, KommoUnavailableError):
        return State.RETRY
    if isinstance(exc, KommoRefusedError):
        return State.FAILED
    return State.UNCONFIRMED


def _alert_words(state: State, exc: KommoError) -> str:
    if state is State.RETRY:
        every = sales_cfg.HANDOFF_RETRY_SEC // 60
        return f"шлюз не ответил — {exc}; повторяем каждые {every} мин"
    if state is State.UNCONFIRMED:
        return f"запись не подтверждена — {exc}; проверить в Kommo руками, автоповтора нет"
    return f"Kommo отказал — {exc}"


async def _claim(session: AsyncSession, row_id: int, now: datetime) -> LeadKommoModel:
    """Сериализуем решение с кнопкой повтора и другими задачами одной переписки."""
    row = await session.get(LeadKommoModel, row_id, populate_existing=True, with_for_update=True)
    if row is None:
        raise LeadKommoGoneError(f"строки лида в Kommo №{row_id} нет — делать нечего")
    if row.state in WORK and row.claimed_at is not None:
        # Старая версия могла отправить запрос, оставив только время захвата.
        if row.claimed_at >= now - timedelta(seconds=sales_cfg.HANDOFF_CLAIM_SEC):
            raise LeadKommoBusyError(f"строку лида в Kommo №{row_id} держит другая задача — позже")
        _refused(row, State.UNCONFIRMED, "Прерванная передача. Нужна сверка с Kommo.")
    return row
