"""Общая выборка писем продаж для автосборки и разбора ожиданий после паузы.

Условия по номерам, состоянию и шагу задаёт вызывающая сторона.
"""

from __future__ import annotations

from sqlalchemy import Select, select

from backend.features.core.models.domain import DomainModel
from backend.features.core.models.outreach import MessageModel
from backend.features.sales.models import SalesLeadModel, SalesThreadModel


def letter_facts() -> Select[tuple[MessageModel, SalesLeadModel, SalesThreadModel, str]]:
    """Связь с лидом определяется по диалогу, домен берётся у лида."""
    return (
        select(MessageModel, SalesLeadModel, SalesThreadModel, DomainModel.host)
        .select_from(MessageModel)
        .join(SalesThreadModel, SalesThreadModel.thread_id == MessageModel.thread_id)
        .join(SalesLeadModel, SalesLeadModel.id == SalesThreadModel.lead_id)
        .join(DomainModel, DomainModel.id == SalesLeadModel.domain_id)
    )
