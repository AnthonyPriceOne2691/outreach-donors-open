"""Лид рекламодателя в Kommo — что отдают выдача переписки (`ThreadView.lead_kommo`) и кнопки лида.

Слова состояния — пакета `features/lead_kommo` (`handoff.said`): экран показывает их как есть. Задача
асинхронная: сразу после «взять в работу» запись ждёт задачи, итог приносит перечитанная переписка.
"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import sales as sales_cfg
from backend.features.core.domain import Stage
from backend.features.core.models.lead_kommo import LeadKommoModel
from backend.features.lead_kommo import handoff as lead_kommo
from backend.features.sales.kommo_types import lead_url


class LeadKommoCard(BaseModel):
    """Запись лида в Kommo — как её знает строка `lead_kommo` сейчас."""

    id: int
    #: Когда лид передан — заведена строка.
    at: datetime
    #: Ответ, который взяли в работу.
    reply_id: int
    #: Код состояния — экрану, чтобы решить, ждать ли итога и красить ли строку; человеку — `words`.
    state: str
    words: str
    #: Номер сделки и ссылка на неё — когда сделка есть (ссылка — если известен поддомен Kommo).
    kommo_lead_id: int | None = None
    deal_url: str | None = None
    #: Кто передал.
    by: str

    @classmethod
    def of(cls, row: LeadKommoModel) -> LeadKommoCard:
        deal = row.kommo_lead_id
        return cls(
            id=row.id,
            at=row.created_at,
            reply_id=row.reply_id,
            state=row.state,
            words=lead_kommo.said(row),
            kommo_lead_id=deal,
            deal_url=lead_url(sales_cfg.KOMMO_SUBDOMAIN, deal)
            if deal and sales_cfg.KOMMO_SUBDOMAIN
            else None,
            by=row.started_by,
        )


async def thread_lead_kommo(
    session: AsyncSession, stage: Stage, thread_id: int
) -> LeadKommoCard | None:
    """Запись лида переписки в Kommo — только у рекламодателей и только если она есть."""
    if stage is not Stage.ADVERTISERS:
        return None
    row = await lead_kommo.of_thread(session, thread_id)
    return LeadKommoCard.of(row) if row is not None else None
