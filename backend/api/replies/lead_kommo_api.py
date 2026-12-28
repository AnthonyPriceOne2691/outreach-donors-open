"""Кнопки лида рекламодателя и Kommo: «Взять в работу» заводит запись, «Передать в CRM ещё раз» —
повторяет отказавшую (`features/lead_kommo/handoff.py`).

Задача — в очередь после коммита (`jobs.queue_soon`: из потока, лежащий Redis не держит маршрут).
Не встала — не отказ: строка закоммичена, срок прохода стоит, её возьмёт круг повторов («later»).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from backend.features.core.domain import Stage
from backend.features.core.models.lead_kommo import LeadKommoModel
from backend.features.core.models.outreach import ReplyModel
from backend.features.lead_kommo import handoff as lead_kommo
from backend.features.lead_kommo import jobs

#: Задача встала в очередь сейчас.
QUEUED = "queued"
#: Очередь не ответила — строку возьмёт круг повторов.
LATER = "later"


@dataclass(frozen=True, slots=True)
class Sent:
    """Что сделала кнопка с Kommo: код для экрана, слова — человеку, ушло ли что-нибудь."""

    code: str
    words: str
    moved: bool


async def start_on_take(
    session: AsyncSession, reply: ReplyModel, stage: Stage | None, *, by: str
) -> LeadKommoModel | None:
    """Запись при «взять в работу» — только у рекламодателя и только при включённой передаче.
    Не коммитит: строка ложится коммитом «взять»."""
    if stage is not Stage.ADVERTISERS:
        return None
    return await lead_kommo.start(session, reply, by=by, now=datetime.now(UTC))


async def queue_after_take(row: LeadKommoModel | None) -> str | None:
    """После коммита «взять»: новая запись — в очередь; уже была (сделка есть, отказ) — её код."""
    if row is None:
        return None
    if row.state != lead_kommo.State.PENDING.value:
        return row.state
    return await _queue(row)


async def _get_or_start(
    session: AsyncSession, reply: ReplyModel, *, by: str, now: datetime
) -> LeadKommoModel | None:
    """Перечитать запись под блокировкой или завести её в той же транзакции."""
    if reply.thread_id is not None:
        row = await lead_kommo.of_thread(session, reply.thread_id, lock=True)
        if row is not None:
            return row
    return await lead_kommo.start(session, reply, by=by, now=now)


async def send_again(session: AsyncSession, reply: ReplyModel, *, by: str) -> Sent:
    """«Передать в CRM ещё раз»: записи нет (взят до включения) — заводится; отказ или повтор —
    снова в работу; сделка есть или запись не подтверждена — ничего: вторая сделка не отзывается.
    Коммитит."""
    now = datetime.now(UTC)
    row = await _get_or_start(session, reply, by=by, now=now)
    moved = row is not None and lead_kommo.again(row, now=now)
    await session.commit()
    if row is None:
        return Sent("off", "передача лидов в Kommo не включена", moved=False)
    if not moved:
        return Sent(row.state, f"в Kommo не отправлено: {lead_kommo.said(row)}", moved=False)
    return Sent(await _queue(row), lead_kommo.said(row), moved=True)


async def _queue(row: LeadKommoModel) -> str:
    return QUEUED if await jobs.queue_soon(row.id) else LATER
