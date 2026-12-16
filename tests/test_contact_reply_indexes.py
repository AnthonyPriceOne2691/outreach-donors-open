"""Индексы писем по адресу и ответов по письму (15.12.2026): вкладка «Письма» рекламодателей и меню
открывались долго — воронка спрашивала письма каждого адреса и ответы на каждое письмо, а план читал
обе таблицы целиком на каждую строку. Проверяется: индексы есть после миграции, её откат их снимает,
там, где они уже стоят, она проходит молча, и поиск по ним идёт."""

from __future__ import annotations

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import Connection, text
from sqlalchemy.ext.asyncio import AsyncSession
from tests.migration_helpers import load_migration

REVISION = "7a3e51c9d2f4_contact_reply_indexes.py"
INDEXES = {"idx_messages_contact_id", "idx_replies_message_id"}


def _standing(connection: Connection) -> set[str]:
    found = connection.execute(text("SELECT indexname FROM pg_indexes"))
    return INDEXES & set(found.scalars())


def _down_and_up_twice(connection: Connection) -> list[set[str]]:
    migration = load_migration(REVISION)
    seen = []
    with Operations.context(MigrationContext.configure(connection)):
        for step in (
            migration.downgrade,
            migration.downgrade,
            migration.upgrade,
            migration.upgrade,
        ):
            step()
            seen.append(_standing(connection))
    return seen


async def test_the_indexes_go_down_and_up_and_may_already_stand(session: AsyncSession) -> None:
    """Второй раз подряд — как на базе, где индексы построили заранее: ничего не падает."""
    connection = await session.connection()

    assert await connection.run_sync(_down_and_up_twice) == [set(), set(), INDEXES, INDEXES]


@pytest.mark.parametrize(
    ("question", "index"),
    [
        ("SELECT 1 FROM messages WHERE contact_id = 1", "idx_messages_contact_id"),
        ("SELECT 1 FROM replies WHERE message_id = 1", "idx_replies_message_id"),
    ],
)
async def test_one_lookup_uses_the_index(session: AsyncSession, question: str, index: str) -> None:
    await session.execute(text("SET LOCAL enable_seqscan = off"))
    plan = await session.execute(text(f"EXPLAIN {question}"))

    assert index in "\n".join(row[0] for row in plan)
