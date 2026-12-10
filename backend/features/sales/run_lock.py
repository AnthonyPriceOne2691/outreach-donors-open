"""Замок прогона сбора на время задачи: проход прогона и его пересуд не идут разом.

Две копии воркера долгих задач продаж (08.12): проверки «идёт ли другая задача» у постановки —
повтор по сроку (`segment_jobs.put_due`), «Продолжить» и «Найти адреса принятым» экрана,
продолжение конвейером (`plan_runs._queued`), запуск пересуда (`api/sales/segment_sites`) — это
«проверил, потом поставил» в Redis. В окне в секунды обе задачи встают в очередь: с одной копией
они шли друг за другом, с двумя пошли бы разом, и проход завёл бы лида сайту, которому пересуд
тут же меняет полосу (сайт с лидом пересуд не трогает только по своему снимку).

**Замок берёт сама задача в начале** — без ожидания (`pg_try_advisory_lock`), на своём соединении
до конца задачи: транзакции задачи коммитятся по ходу, а замок уровня сессии базы держится, и
соединение замка не стоит с открытой транзакцией. Занято — задача кончается словами
(`RunBusyError`, постоянный отказ: повтор очереди не поможет), никто никого не ждёт. Конец задачи
закрывает соединение замка, и база снимает замок; воркер убит — тоже.

Соединение замка — своё на задачу: +1 к соединениям базы у идущего прохода или пересуда.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine

#: Класс замка прогона; второй ключ — номер прогона. «SRUN» в ASCII: укладывается в int4.
RUN_LOCK = 0x5352554E


class RunBusyError(RuntimeError):
    """Замок прогона держит другая задача — проход или пересуд того же прогона."""

    permanent = True


@asynccontextmanager
async def held(engine: AsyncEngine, run_id: int, busy: str) -> AsyncIterator[None]:
    """Замок прогона `run_id` — до выхода; держит другая задача — `RunBusyError` словами `busy`."""
    async with engine.connect() as conn:
        try:
            taken = await conn.scalar(select(func.pg_try_advisory_lock(RUN_LOCK, run_id)))
            await conn.commit()  # замок уровня сессии переживает конец транзакции
            if not taken:
                raise RunBusyError(busy)
            yield
        finally:
            await conn.invalidate()  # соединение — закрыть, а не в пул: с ним уходит и замок
