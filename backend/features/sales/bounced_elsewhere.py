"""Отказы доставки по адресу во всех направлениях перед первым письмом продаж.

Время отказа отдельно не хранится. Для отказа берём время отправки, для доставки —
время доставки, с запасным временем отправки для старых записей. Позднейшая доставка
снимает только более ранние отказы. Отсрочка сама по себе статус письма не меняет.
"""

from __future__ import annotations

from collections.abc import Collection
from datetime import UTC, datetime, timedelta

from sqlalchemy import String, any_, bindparam, case, func, select
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession

from backend.features.core.domain import MessageStatus, Stage
from backend.features.core.models.donor import ContactModel
from backend.features.core.models.outreach import CampaignModel, MessageModel
from backend.features.letters import delivery_trouble as trouble
from backend.features.letters.delivery_trouble import Trouble
from backend.features.sales.models import SalesLeadModel, SalesThreadModel

WINDOW = timedelta(days=180)
WORDS = "за последние 180 дней был отказ доставки на этот адрес — первое письмо не уходит"
_TEMPORARY = frozenset(
    {
        Trouble.TRY_LATER,
        Trouble.MAILBOX_FULL,
        Trouble.RATE_LIMITED,
        Trouble.RECIPIENT_DNS,
        Trouble.UNREACHABLE,
        Trouble.ORG_FILTER,
    }
)


def _temporary(failure: str | None, kind: str | None, reason: str | None) -> bool:
    """Событие soft отдельно не записывается. Используем признаки из истории письма."""
    text = trouble.clean(failure)
    code = trouble.ENHANCED.search(text) or trouble.BASIC.search(text)
    if code and code.group(1).startswith("4"):
        return True
    return trouble.refused_kind(failure, deferred_kind=kind, deferred_reason=reason) in _TEMPORARY


async def blocked(
    session: AsyncSession, leads: Collection[SalesLeadModel], now: datetime | None = None
) -> frozenset[str]:
    """Один запрос на всю партию. Массив адресов занимает один параметр PostgreSQL."""
    addresses = {lead.email.strip().lower() for lead in leads}
    if not addresses:
        return frozenset()
    moment = now or datetime.now(UTC)
    message = MessageModel
    recipient = case(
        (CampaignModel.stage == Stage.SALES, SalesLeadModel.email), else_=ContactModel.email
    )
    email = func.lower(func.trim(recipient)).label("delivery_address")
    at = case(
        (
            message.status == MessageStatus.DELIVERED,
            func.coalesce(message.delivered_at, message.sent_at),
        ),
        else_=message.sent_at,
    ).label("outcome_at")
    batch = bindparam("delivery_addresses", sorted(addresses), type_=ARRAY(String()))
    query = (
        select(
            email,
            at,
            message.status,
            message.failure_reason,
            message.deferred_kind,
            message.deferred_reason,
        )
        .select_from(message)
        .join(CampaignModel, CampaignModel.id == message.campaign_id)
        .outerjoin(ContactModel, ContactModel.id == message.contact_id)
        .outerjoin(SalesThreadModel, SalesThreadModel.thread_id == message.thread_id)
        .outerjoin(SalesLeadModel, SalesLeadModel.id == SalesThreadModel.lead_id)
        .where(
            message.status.in_((MessageStatus.BOUNCED, MessageStatus.DELIVERED)),
            at.between(moment - WINDOW, moment),
            email == any_(batch),
        )
        .order_by(at.desc(), (message.status == MessageStatus.BOUNCED).desc())
    )
    latest: dict[str, MessageStatus] = {}
    rows = await session.execute(query)
    for address, _, status, failure, kind, reason in rows.tuples():
        if status is MessageStatus.BOUNCED and _temporary(failure, kind, reason):
            continue
        latest.setdefault(address, status)
    return frozenset(key for key, status in latest.items() if status is MessageStatus.BOUNCED)
