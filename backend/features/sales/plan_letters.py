"""Письма первыми — порядком в очереди, а не ожиданием: сборку ставит сам проход конвейера.

Сборку очереди продаж и прогоны «Плана работ» берут одни воркеры (`sales-bulk`). Раньше прогон ждал и
сборку, которая идёт, и ту, что только нужна автосборке, — а ставил её лишь проход автосборки, раз в
`SALES_AUTOBUILD_PASS_SEC`: всё это время сбор стоял. Теперь (16.12.2026) проход конвейера, у которого
есть место прогону, ставит нужную сборку сразу, а прогон идёт своим чередом — в очередь за ней: воркер
один — письма возьмут раньше сбора, воркеров больше — сборка и прогон идут рядом.

**До замков плана.** Постановка сборки кончается коммитом (`autobuild.run`), а коммит отпустил бы
строки плана и гипотезы посреди хода: кнопка «Остановить» успела бы между проверкой и прогоном.

**Тот же проход, что у автосборки** (`autobuild.step`): исход прошлой сборки запоминается до новой,
решение, запись журнала и тревога — одни. Вторую сборку рядом с идущей он не ставит.

**Сборка без толку — не чаще, чем у автосборки.** Прошлая сборка гипотезы упала, встала или не дала
ни одного нового письма (`autobuild_rest.gained`) — следующую ставит проход автосборки в свой срок:
конвейер ходит чаще и повторял бы её, тратя модель на те же лиды. Прогон и тогда не ждёт.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime

from redis.exceptions import RedisError
from rq import Queue
from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import sales as sales_cfg
from backend.features.sales import autobuild
from backend.features.sales.autobuild_rest import gained

logger = logging.getLogger(__name__)


async def build_first(session: AsyncSession, jobs: Queue, *, now: datetime) -> None:
    """Автосборке нужна сборка и есть кого собрать — поставить её сейчас, раньше прогона плана.
    Зовут до замков строк плана: постановка коммитит сессию."""
    if not sales_cfg.AUTOBUILD:
        return
    wanted = await autobuild.plan(session, jobs, now=now)
    if wanted.hypothesis_id is None:
        return
    try:
        useful = await asyncio.to_thread(gained, jobs, wanted.hypothesis_id)
    except RedisError as exc:
        # Прогон в этом проходе тоже не встанет: молчащая очередь — тормоз (`plan_gates`).
        logger.warning("конвейер плана: сборка писем не поставлена", extra={"error": str(exc)})
        return
    if useful:
        # Повторный выбор может дать другую гипотезу, для которой gained ещё не проверяли.
        await autobuild.step(session, jobs, now=now, checked_id=wanted.hypothesis_id)
