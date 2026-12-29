"""Повторы адресов при загрузке лидов из файла или таблицы.

Сверяем адреса всех гипотез и предыдущих строк файла перед созданием доменов.
Блокировку до конца транзакции разделяют все вызовы загрузки продаж.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.features.sales.models import SalesLeadModel

if TYPE_CHECKING:
    from backend.features.sales.intake import Lead, Preview, Problem


async def _existing(session: AsyncSession, leads: list[Lead], chunk: int) -> dict[str, int]:
    """Адрес → гипотеза первого лида, как при поиске оригинала в очистке."""
    # У адреса нет уникального индекса. Следующий импорт читает после фиксации предыдущего.
    await session.execute(select(func.pg_advisory_xact_lock(func.hashtext("sales.intake"))))
    emails = sorted({lead.email for lead in leads})
    owners: dict[str, int] = {}
    email = func.lower(SalesLeadModel.email)
    for start in range(0, len(emails), chunk):
        query = (
            select(email, SalesLeadModel.hypothesis_id)
            .where(email.in_(emails[start : start + chunk]))
            .order_by(SalesLeadModel.id)
        )
        for address, owner in (await session.execute(query)).tuples():
            owners.setdefault(address, owner)
    return owners


async def exclude(
    session: AsyncSession,
    found: Preview,
    hypothesis_id: int,
    problem: type[Problem],
    chunk: int,
) -> None:
    """Оставить новых лидов и обновить отчёт с исходными номерами строк файла."""
    owners = await _existing(session, found.leads, chunk)
    fresh: list[Lead] = []
    refused: dict[int, Problem] = {}
    for lead in found.leads:
        owner = owners.get(lead.email)
        if owner is None:
            owners[lead.email] = hypothesis_id
            fresh.append(lead)
            continue
        reason = "уже есть" if owner == hypothesis_id else f"уже есть в другой гипотезе №{owner}"
        refused[lead.line] = problem(lead.line, reason, lead.email)
    found.leads[:] = fresh
    notes = [note for note in found.problems if note.line not in refused]
    found.problems[:] = sorted([*notes, *refused.values()], key=lambda note: note.line)
