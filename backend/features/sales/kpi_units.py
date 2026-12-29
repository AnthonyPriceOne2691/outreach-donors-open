"""Строка 56. Единицы KPI 1 Продаж за календарный месяц Москвы.

Берём полные итоги категорий, включая результаты сверх размера выборки.
Каждая оценка сайта имеет собственный ID. Первые письма и добивки
образуют одну единицу. Черновики агента учитываются отдельно.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from backend.features.sales import kpi_export, kpi_totals


@dataclass(frozen=True, slots=True)
class MonthlyUnits:
    sites: int
    letters: int
    replies: int
    agent_drafts: int


async def read_units(
    session: AsyncSession,
    month: str,
    *,
    now: datetime | None = None,
) -> MonthlyUnits:
    """Получаем три единицы и справочное число черновиков одним запросом."""
    query = kpi_totals.for_month(month, now=now)
    async with kpi_export.snapshot(session) as reader:
        result = await reader.execute(query)
        totals = {row.code: row.total for row in result}
    return MonthlyUnits(
        sites=totals[1],
        letters=totals[2] + totals[3],
        replies=totals[4],
        agent_drafts=totals[5],
    )
