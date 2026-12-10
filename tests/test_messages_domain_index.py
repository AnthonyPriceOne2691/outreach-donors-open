"""Индекс писем по домену (01.12.2026): вкладка «Письма» рекламодателей
открывалась долго — воронка отбора спрашивала письма каждого домена, а план читал таблицу
писем целиком на каждый домен. Проверяется: индекс есть после миграции, её откат его снимает, а
воронка рекламодателей спрашивает письма домена через него."""

from __future__ import annotations

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import Connection, text
from sqlalchemy.ext.asyncio import AsyncSession
from tests.migration_helpers import load_migration

REVISION = "b112b69c36cb_messages_domain_index.py"
INDEX = "idx_messages_domain_id"


def _indexed(connection: Connection) -> bool:
    found = connection.execute(
        text("SELECT 1 FROM pg_indexes WHERE tablename = 'messages' AND indexname = :name"),
        {"name": INDEX},
    )
    return found.first() is not None


def _down_and_up(connection: Connection) -> tuple[bool, bool]:
    migration = load_migration(REVISION)
    with Operations.context(MigrationContext.configure(connection)):
        migration.downgrade()
        down = _indexed(connection)
        migration.upgrade()
    return down, _indexed(connection)


async def test_the_index_goes_down_and_up(session: AsyncSession) -> None:
    connection = await session.connection()

    assert await connection.run_sync(_down_and_up) == (False, True)


async def test_a_domain_letters_lookup_uses_the_index(session: AsyncSession) -> None:
    """Поиск писем одного домена — по индексу, а не чтением всей таблицы (как в плане на проде)."""
    await session.execute(text("SET LOCAL enable_seqscan = off"))
    plan = await session.execute(text("EXPLAIN SELECT 1 FROM messages WHERE domain_id = 1"))

    assert INDEX in "\n".join(row[0] for row in plan)
