"""Ожидающие письма продаж перед возобновлением рассылки. Только чтение.

Первое письмо ждёт с момента постановки в очередь. Срок добивки хранится
на предыдущем письме, поэтому его номер остаётся идентификатором строки,
а шаг показывает предстоящую добивку. Повторно созданная строка добивки
в состоянии QUEUED сама по себе вторым ожиданием не является.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import and_, case, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.features.core.domain import MessageStatus, Stage
from backend.features.core.models.outreach import CampaignModel, MessageModel
from backend.features.letters.chain import FIRST_STEP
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

    @property
    def first(self) -> bool:
        return self.step == FIRST_STEP


async def rows(session: AsyncSession, *, now: datetime | None = None) -> list[ResumeRow]:
    """Очередь и все назначенные добивки, включая будущие, на один момент UTC.

    Внешние соединения сохраняют письмо без связи с лидом в общем счёте.
    Недостающие номера остаются пустыми, чтобы такое письмо было видно.
    """
    today = (now or datetime.now(UTC)).astimezone(UTC).date()
    message = MessageModel
    first = and_(message.status == MessageStatus.QUEUED, message.step == FIRST_STEP)
    due = case((first, message.created_at), else_=message.next_action_at).label("due_at")
    step = case((first, message.step), else_=message.step + 1).label("pending_step")
    statement = (
        select(message.id, SalesThreadModel.lead_id, SalesLeadModel.hypothesis_id, step, due)
        .select_from(message)
        .join(CampaignModel, CampaignModel.id == message.campaign_id)
        .outerjoin(SalesThreadModel, SalesThreadModel.thread_id == message.thread_id)
        .outerjoin(SalesLeadModel, SalesLeadModel.id == SalesThreadModel.lead_id)
        .where(
            CampaignModel.stage == Stage.SALES,
            message.answers_reply_id.is_(None),
            or_(first, and_(*followup_pending())),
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
        )
        for message_id, lead_id, hypothesis_id, pending_step, due_at in found.tuples()
    ]
