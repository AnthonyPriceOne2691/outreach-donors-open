"""Транзакционный захват ответа перед платным разбором цены.

Конкурирующий обработчик сразу пропускает занятый ответ. PostgreSQL освобождает
замок при завершении транзакции или закрытии простаивающего соединения.
Решение человека остаётся доступным во время ожидания модели.
"""

from __future__ import annotations

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from backend.features.core.models.outreach import ReplyModel

# Отдельное пространство двухкомпонентных замков PostgreSQL для разбора ответов.
_PARSE_LOCK = 0x52504C59
# Простой с запасом на чтение вложений и ожидание модели.
PARSE_IDLE_MS = 15 * 60 * 1000


async def claim_parse(session: AsyncSession, reply: ReplyModel) -> bool:
    """Занять разбор до фиксации снимка или отката попытки.

    Более короткий срок простоя, установленный для сессии, сохраняется.
    Настройка действует только в текущей транзакции.
    """
    await session.flush()
    await session.execute(
        text(
            "SELECT set_config('idle_in_transaction_session_timeout', "
            "LEAST(NULLIF(setting::integer, 0), :ms)::text, true) "
            "FROM pg_settings WHERE name = 'idle_in_transaction_session_timeout'"
        ),
        {"ms": PARSE_IDLE_MS},
    )
    taken = await session.scalar(select(func.pg_try_advisory_xact_lock(_PARSE_LOCK, reply.id)))
    if not taken:
        return False
    # Объект в сессии мог быть прочитан до коммита предыдущей попытки.
    await session.refresh(reply)
    return True
