"""Автопередача лида рекламодателя в Kommo по виду ответа — без человека (07.12.2026).

Кнопка «Взять в работу» берёт лид и заводит сделку (`lead_kommo/handoff.start`). Уверенный «интерес»
модели (`advertiser_reply.Read.sure`) делает то же сам: проход вида ответа (`reply_kind_pass._hand`)
берёт лид в работу от имени модели (`lead_decision.MODEL_BY`) и ставит задачу сделки после своего
коммита. Путь сделки — тот же, что у кнопки: строка `lead_kommo` (одна на переписку,
`uq_lead_kommo_thread`), задача очереди продаж, повтор — проход reaper.

**Выключена по умолчанию** (`OUTREACH_LEAD_KOMMO_AUTO`, `config/reply_kind.py`), и без тега сделки
(`OUTREACH_LEAD_KOMMO_TAG`) не уходит ничего. Вид — только «интерес» (`KINDS`): вопрос о цене и их
прайс — следующим шагом, со своей границей видов.

**Когда не передаёт, хотя модель назвала интерес**, — ответ ждёт человека, как ждал, а в снимке —
почему (`hand_held`): рубильник выключен, тега нет, вид не уверенный; в диалоге решал человек, мы уже
ответили, ждёт переадресация или раньше ждёт другой ответ (`reply_kind_pass`); по переписке уже есть
запись Kommo — вторая сделка не заводится; ответ успели решить, пока модель читала.

**Лид, взятый моделью, человек перебирает «Взять в работу»** (`lead_refusal.lift_model_marks`): его
решение встаёт поверх, вторая сделка не заводится. Вебхук CRM (`OUTREACH_LEAD_WEBHOOK_URL`)
автопередача не зовёт: её путь — Kommo.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import reply_kind as cfg
from backend.features.access.repository import AccessRepository
from backend.features.core.domain import AuditAction, Stage
from backend.features.core.models.outreach import ReplyModel
from backend.features.lead_kommo import handoff, jobs
from backend.features.replies import lead_refusal
from backend.features.replies.advertiser_reply import UNSURE, Kind, Read
from backend.features.replies.lead_decision import MODEL_BY
from backend.features.replies.repository import LeadError, ReplyRepository

__all__ = [
    "IN_KOMMO",
    "KINDS",
    "KOMMO_OFF",
    "SWITCHED_OFF",
    "Handed",
    "gate",
    "hand",
    "leads",
    "queue_after",
]

logger = logging.getLogger(__name__)

#: Виды ответа, по которым лид уходит в Kommo без человека.
KINDS = frozenset({Kind.INTERESTED})

SWITCHED_OFF = "автопередача в Kommo выключена рубильником"
KOMMO_OFF = "передача лидов в Kommo не включена: тег сделки не задан"
IN_KOMMO = "по переписке уже есть запись Kommo — {words}"
#: Что пишет журнал действий: кто решил — модель, а не нажатие.
ACTION = "лид взят в работу и передаётся в Kommo: решила модель"


@dataclass(frozen=True, slots=True)
class Handed:
    """Лид взят моделью: строка передачи, задачу которой ставят после коммита прохода."""

    row_id: int


def leads(read: Read) -> bool:
    """Ведёт ли вид ответа к автопередаче."""
    return read.kind in KINDS


def gate(read: Read) -> str | None:
    """Почему автопередачи нет по настройкам и самому ответу. `None` — есть."""
    if not cfg.LEAD_KOMMO_AUTO:
        return SWITCHED_OFF
    if not handoff.enabled():
        return KOMMO_OFF
    if not read.sure:
        return UNSURE
    return None


async def hand(
    session: AsyncSession, reply: ReplyModel, read: Read, *, now: datetime
) -> tuple[Handed | None, str | None]:
    """Взять лид в работу от имени модели и завести строку сделки — как кнопка, тем же путём.
    Не коммитит: коммит — у прохода, задача — после него. `(Handed, None)` — взят; `(None,
    почему)` — нет, ответ ждёт человека."""
    if reply.thread_id is None:
        return None, "ответ без переписки"
    found = await handoff.of_thread(session, reply.thread_id)
    if found is not None:
        return None, IN_KOMMO.format(words=handoff.said(found))
    try:
        await ReplyRepository(session).take_lead(reply, by=MODEL_BY, now=now)
    except LeadError as exc:
        logger.info("автопередача: ответ №%s решили, пока модель читала: %s", reply.id, exc)
        return None, str(exc)
    await session.flush()
    await lead_refusal.cover_earlier(session, reply)
    await AccessRepository(session).record(
        AuditAction.LEAD_TAKEN,
        target=f"reply:{reply.id}",
        details={
            "действие": ACTION,
            "слова ответа": read.quote,
            "уверенность": round(read.confidence, 2),
        },
        stage=Stage.ADVERTISERS,
    )
    row = await handoff.start(session, reply, by=MODEL_BY, now=now)
    if row is None:
        # Не бывает: тег проверен в `gate`, переписка — выше. Взятый без строки сделки лид ушёл бы
        # из «ждут человека» мимо Kommo — проход падает, и коммита нет.
        raise RuntimeError(f"ответ №{reply.id}: {KOMMO_OFF}")
    return Handed(row_id=row.id), None


async def queue_after(handed: Handed | None) -> None:
    """После коммита прохода — задача сделки взятого моделью лида. Очередь не ответила — не отказ:
    строка закоммичена, её возьмёт круг повторов (`lead_kommo/jobs.queue_soon`)."""
    if handed is not None:
        await jobs.queue_soon(handed.row_id)
