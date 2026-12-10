"""Очистка продаж: лиды партии — под замком их строк.

**Лидов партии проход очистки берёт под замок их строк** (`claimed`: `FOR UPDATE SKIP LOCKED`, как у
перепроверки по сроку и «Повторить сейчас»; две копии воркера долгих задач, 08.12). Лида, которого
держит другая задача или которого она решила, пока проход ждал своей партии, проход пропускает:
Hunter за один адрес платится один раз, и исход другой задачи не затирается. Сборка письма этих
лидов не ждёт: она держит только «готовых» с подтверждённым адресом (`off_queue.still_ready`), а
очистка берёт `new` и «готовых» с неподтверждённым (`verifier.due`).

Замок живёт до коммита партии — коммитит проход очистки (`cleaning._round`).
"""

from __future__ import annotations

import logging
from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.features.sales.models import SalesLeadModel

logger = logging.getLogger(__name__)

#: Поля лида, по которым проход видит, что лида решила другая задача, пока он ждал своей партии:
#: статус, вердикт и срок перепроверки. Время правки очистка не двигает (`clean_write`), по нему не
#: узнать; имя и компанию она не пишет — их правка лида не делает чужим.
DECIDED_BY = (
    "status",
    "rejection_reason",
    "cleaning_note",
    "verification_status",
    "verified_at",
    "verify_again_at",
    "verify_since",
)


def _decision(lead: SalesLeadModel) -> tuple[object, ...]:
    return tuple(getattr(lead, name) for name in DECIDED_BY)


async def claimed(session: AsyncSession, leads: Sequence[SalesLeadModel]) -> list[SalesLeadModel]:
    """Лиды партии, которых проход берёт, — под замком строк до коммита партии, в прежнем порядке.

    Пропускает лида, чью строку держит другая задача (`SKIP LOCKED`: очистка, перепроверка по сроку,
    проход прогона), и лида, которого другая задача решила после того, как проход его прочёл: его
    строка перечитывается под замком (`populate_existing`) и сверяется с прочитанным. Лиды,
    заведённые в транзакции вызывающего, свои: `flush` даёт им номера до сверки, а их строки
    держит она же."""
    if not leads:
        return []
    await session.flush()
    seen = {lead.id: _decision(lead) for lead in leads}
    fresh = await session.scalars(
        select(SalesLeadModel)
        .where(SalesLeadModel.id.in_(sorted(seen)))
        .order_by(SalesLeadModel.id)
        .with_for_update(skip_locked=True)
        .execution_options(populate_existing=True)
    )
    mine = {lead.id for lead in fresh if _decision(lead) == seen[lead.id]}
    if skipped := len(seen) - len(mine):
        logger.info(
            "продажи: очистка пропустила лидов — их держит или уже решила другая задача",
            extra={"skipped": skipped, "batch": len(seen)},
        )
    return [lead for lead in leads if lead.id in mine]
