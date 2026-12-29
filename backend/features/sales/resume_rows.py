"""Ожидающие письма продаж перед возобновлением рассылки. Только чтение.

Первое письмо ждёт с момента постановки в очередь. Срок добивки хранится
на предыдущем письме, поэтому его номер остаётся идентификатором строки,
а шаг показывает предстоящую добивку. Пока срок сохранён, созданная
добивка не добавляет второго ожидания. Если срок погашен, а добивка
осталась в очереди, показываем её для ручной сверки с момента создания.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import ColumnElement, and_, case, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from backend.features.core.domain import MessageStatus, Stage
from backend.features.core.models.outreach import CampaignModel, MessageModel
from backend.features.letters.chain import CHAINABLE, FIRST_STEP, MAX_STEPS
from backend.features.outreach.repository import followup_pending
from backend.features.sales.models import SalesLeadModel, SalesThreadModel


@dataclass(frozen=True, slots=True)
class ResumeRow:
    """Одно ожидание. Шаги нумеруются как в messages, начиная с нуля."""

    message_id: int
    lead_id: int | None
    hypothesis_id: int | None
    step: int
    due_at: datetime
    waiting_days: int
    manual_thread_id: int | None = None

    @property
    def first(self) -> bool:
        return self.step == FIRST_STEP


def _interrupted() -> ColumnElement[bool]:
    """Созданная добивка без срока на предыдущем отправленном шаге той же переписки."""
    previous = aliased(MessageModel)
    message = MessageModel
    cleared = (
        select(previous.id)
        .where(
            previous.thread_id == message.thread_id,
            previous.campaign_id == message.campaign_id,
            previous.step == message.step - 1,
            previous.status.in_(CHAINABLE),
            previous.answers_reply_id.is_(None),
            previous.next_action_at.is_(None),
        )
        .exists()
    )
    return and_(
        message.status == MessageStatus.QUEUED,
        message.step > FIRST_STEP,
        message.step < MAX_STEPS,
        cleared,
    )


async def rows(session: AsyncSession, *, now: datetime | None = None) -> list[ResumeRow]:
    """Очередь и все назначенные добивки, включая будущие, на один момент UTC.

    Внешние соединения сохраняют письмо без связи с лидом в общем счёте.
    Недостающие номера остаются пустыми, чтобы такое письмо было видно.
    """
    today = (now or datetime.now(UTC)).astimezone(UTC).date()
    message = MessageModel
    queued = message.status == MessageStatus.QUEUED
    first = and_(queued, message.step == FIRST_STEP)
    due = case((queued, message.created_at), else_=message.next_action_at).label("due_at")
    step = case((queued, message.step), else_=message.step + 1).label("pending_step")
    manual = case((and_(queued, message.step > FIRST_STEP), message.thread_id))
    statement = (
        select(
            message.id,
            SalesThreadModel.lead_id,
            SalesLeadModel.hypothesis_id,
            step,
            due,
            manual,
        )
        .select_from(message)
        .join(CampaignModel, CampaignModel.id == message.campaign_id)
        .outerjoin(SalesThreadModel, SalesThreadModel.thread_id == message.thread_id)
        .outerjoin(SalesLeadModel, SalesLeadModel.id == SalesThreadModel.lead_id)
        .where(
            CampaignModel.stage == Stage.SALES,
            message.answers_reply_id.is_(None),
            or_(first, and_(*followup_pending()), _interrupted()),
        )
        .order_by(due, message.id)
    )
    with session.no_autoflush:
        found = await session.execute(statement)
    return [
        ResumeRow(
            message_id=message_id,
            lead_id=lead_id,
            hypothesis_id=hypothesis_id,
            step=pending_step,
            due_at=due_at,
            waiting_days=max(0, (today - due_at.astimezone(UTC).date()).days),
            manual_thread_id=manual_id,
        )
        for message_id, lead_id, hypothesis_id, pending_step, due_at, manual_id in found.tuples()
    ]
