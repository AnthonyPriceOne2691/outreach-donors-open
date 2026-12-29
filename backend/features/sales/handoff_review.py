"""Проверка передачи лидов телемаркетологу, №2610, строка 62, этап 1.

Запуск из корня проекта — python -m backend.features.sales.handoff_review

Воронка считает заведённые передачи. Здесь для каждого лида читаем последнюю
передачу по updated_at и номеру. Если передачи нет, берём последний ответ
с handoff_error по явной связи диалога продаж с лидом. Ошибку, оставшуюся
только в журнале, по этим таблицам восстановить нельзя.

Telegram подтверждает приём личного сообщения. Состояние SENT со сроком
повтора относится к копии в группу. Номер сделки и результат последней
записи Kommo показываем отдельно, поскольку отказать может и примечание.
Дни считаем по календарю UTC от начала выбранной передачи или ответа.

Команда работает в снимке REPEATABLE READ, READ ONLY с откатом. Запросы
не загружают адреса, переписку, ссылки и тексты ошибок. Задачи не ставятся.
Проверка — tests/test_sales_handoff_review.py и tests/test_sales_contour.py.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.features.core.models.outreach import ReplyModel
from backend.features.sales.kpi_export import snapshot
from backend.features.sales.models import (
    HandoffKommo,
    HandoffTelegram,
    SalesHandoffModel,
    SalesThreadModel,
)
from backend.shared.database.base import SessionFactory, engine

KOMMO_LABELS = {
    HandoffKommo.PENDING: "ожидает записи",
    HandoffKommo.RETRY: "ожидает повтора",
    HandoffKommo.UNCONFIRMED: "исход неизвестен",
    HandoffKommo.FAILED: "отказ",
    HandoffKommo.DONE: "дошло",
    HandoffKommo.OFF: "отключено",
}


@dataclass(frozen=True, slots=True)
class ReviewRow:
    """Текущее состояние передачи одного лида без контактных данных."""

    lead_id: int
    thread_id: int
    handoff_id: int | None
    deal_id: int | None
    kommo: HandoffKommo | None
    telegram: HandoffTelegram | None
    telegram_due_at: datetime | None
    since: datetime
    days: int

    @property
    def kommo_label(self) -> str:
        if self.kommo is None:
            return "не начато"
        if self.kommo is HandoffKommo.DONE and self.deal_id is None:
            return "закрыто без номера сделки"
        return KOMMO_LABELS[self.kommo]

    @property
    def telegram_label(self) -> str:
        if self.telegram is None:
            return "не начато"
        if self.telegram is HandoffTelegram.SENT:
            return "дошло"
        if self.telegram is HandoffTelegram.PENDING:
            return "ожидает отправки"
        if self.telegram_due_at is not None:
            return "не доставлено, ожидает повтора"
        return "не доставлено"

    @property
    def group_retry(self) -> bool:
        return self.telegram is HandoffTelegram.SENT and self.telegram_due_at is not None

    @property
    def action(self) -> str:
        """Окончательный сбой требует человека даже при ожидании другого канала."""
        failed_personal = (
            self.telegram is HandoffTelegram.UNDELIVERED and self.telegram_due_at is None
        )
        if self.kommo is HandoffKommo.UNCONFIRMED:
            if failed_personal:
                return "проверить сделку и разобрать вручную недоставку"
            return "проверить сделку"
        if self.handoff_id is None or self.kommo is HandoffKommo.FAILED or failed_personal:
            return "разобрать вручную"
        if self.kommo in (HandoffKommo.PENDING, HandoffKommo.RETRY):
            return "ждать"
        if self.telegram is not HandoffTelegram.SENT:
            return "ждать"
        return "действий не требуется"


def _days(now: datetime, since: datetime) -> int:
    return max(0, (now.astimezone(UTC).date() - since.astimezone(UTC).date()).days)


async def _started(session: AsyncSession, now: datetime) -> dict[int, ReviewRow]:
    handoff = SalesHandoffModel
    # DISTINCT ON оставляет первую запись каждого лида в заданном порядке.
    query = (
        select(
            handoff.lead_id,
            handoff.thread_id,
            handoff.id,
            handoff.kommo_lead_id,
            handoff.kommo,
            handoff.telegram,
            handoff.telegram_due_at,
            handoff.created_at,
        )
        .distinct(handoff.lead_id)
        .order_by(handoff.lead_id, handoff.updated_at.desc(), handoff.id.desc())
    )
    found = {}
    result = await session.execute(query)
    for lead, thread, key, deal, kommo, telegram, due, since in result.tuples():
        found[lead] = ReviewRow(
            lead_id=lead,
            thread_id=thread,
            handoff_id=key,
            deal_id=deal,
            kommo=kommo,
            telegram=telegram,
            telegram_due_at=due,
            since=since,
            days=_days(now, since),
        )
    return found


async def _missing(session: AsyncSession, now: datetime) -> list[ReviewRow]:
    """Ошибка запуска учитывается только у лида без единой передачи."""
    link = SalesThreadModel
    reply = ReplyModel
    started = select(SalesHandoffModel.id).where(SalesHandoffModel.lead_id == link.lead_id)
    query = (
        select(link.lead_id, link.thread_id, func.max(reply.created_at))
        .select_from(link)
        .join(reply, reply.thread_id == link.thread_id)
        .where(
            func.btrim(reply.model_parse["handoff_error"].as_string()) != "",
            ~started.exists(),
        )
        .group_by(link.lead_id, link.thread_id)
    )
    return [
        ReviewRow(
            lead_id=lead,
            thread_id=thread,
            handoff_id=None,
            deal_id=None,
            kommo=None,
            telegram=None,
            telegram_due_at=None,
            since=since,
            days=_days(now, since),
        )
        for lead, thread, since in (await session.execute(query)).tuples()
    ]


async def rows(session: AsyncSession, *, now: datetime) -> list[ReviewRow]:
    """Все подтверждённые попытки передачи, по одной строке на лида."""
    if now.utcoffset() is None:
        raise ValueError("Для проверки передачи требуется часовой пояс")
    with session.no_autoflush:
        found = await _started(session, now)
        for item in await _missing(session, now):
            found[item.lead_id] = item
    return [found[key] for key in sorted(found)]


def render(items: Sequence[ReviewRow]) -> str:
    """Показываем только номера, состояния, возраст и следующее действие."""
    lines = [
        "Личное сообщение — «дошло» означает, что Telegram принял сообщение.",
        "Лид | Диалог | Передача | Сделка | Kommo | Telegram лично | Дней | Действие",
    ]
    for item in items:
        handoff = str(item.handoff_id) if item.handoff_id is not None else "сбой запуска"
        deal = str(item.deal_id) if item.deal_id is not None else "—"
        group = " (повтор копии в группу)" if item.group_retry else ""
        lines.append(
            f"{item.lead_id} | {item.thread_id} | {handoff} | {deal} | "
            f"{item.kommo_label} | {item.telegram_label}{group} | {item.days} | {item.action}"
        )
    lines.append(f"Всего лидов — {len(items)}")
    return "\n".join(lines)


async def command(session: AsyncSession, *, now: datetime) -> int:
    async with snapshot(session) as reader:
        items = await rows(reader, now=now)
    print(render(items))
    return 0


async def main() -> int:
    try:
        async with SessionFactory() as session:
            return await command(session, now=datetime.now(UTC))
    finally:
        await engine.dispose()


if __name__ == "__main__":
    engine.echo = False
    raise SystemExit(asyncio.run(main()))
