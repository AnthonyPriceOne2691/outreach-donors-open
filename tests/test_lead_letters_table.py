"""Таблица писем лиду рекламодателя без человека (`lead_letters`, 02.12.2026).

Проверяется: одно уточнение и один таймер на переписку и одна строка на ответ — ключами базы, а не
дисциплиной прохода; строка уходит вместе с ответом, а с письмом — только ссылка на него; слова вида,
состояния и решения лида умещаются в свои строковые колонки — новое слово не требует миграции.
Ревизия — вниз и вверх на базе теста, и откат снимает только метки модели этих решений: такие лиды
снова ждут человека, а отказы модели и решения людей остаются.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from enum import StrEnum

import pytest
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from backend.features.core.domain import ReplyDecision, ReplyKind, Stage
from backend.features.core.models.lead_letter import LeadLetterModel
from backend.features.core.models.outreach import MessageModel, ReplyModel
from backend.features.replies.lead_park import Kind, State
from backend.features.replies.lead_refusal import MODEL_BY
from sqlalchemy import Column, Connection, delete, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from tests.migration_helpers import load_migration
from tests.thread_letters import first_letter

REVISION = "35fe212c7c8b_lead_letters.py"
NOW = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)
PERSON = "анна@site.test"


async def _replies(session: AsyncSession, count: int) -> tuple[MessageModel, list[ReplyModel]]:
    """Первое письмо рекламодателю и `count` ответов человека в его переписке."""
    first = await first_letter(session, host="lead.example.test", stage=Stage.ADVERTISERS)
    replies = [
        ReplyModel(thread_id=first.thread_id, kind=ReplyKind.HUMAN, raw_body=f"answer {number}")
        for number in range(count)
    ]
    session.add_all(replies)
    await session.flush()
    return first, replies


def _letter(reply: ReplyModel, kind: Kind, **values: object) -> LeadLetterModel:
    assert reply.thread_id is not None
    return LeadLetterModel(
        reply_id=reply.id, thread_id=reply.thread_id, kind=kind, due_at=NOW, **values
    )


class TestKeys:
    async def test_one_clarify_and_one_timer_per_thread(self, session: AsyncSession) -> None:
        """Второго уточнения в переписке нет, и снятый таймер заново не ставится: третий ответ
        того же диалога строки своего вида не получит, что бы ни решил проход."""
        _, (first, second, third) = await _replies(session, 3)
        session.add_all([_letter(first, Kind.CLARIFY), _letter(second, Kind.TIMER)])
        await session.flush()

        with pytest.raises(IntegrityError, match="uq_lead_letters_thread_kind"):
            async with session.begin_nested():
                session.add(_letter(third, Kind.CLARIFY))
                await session.flush()

    async def test_one_row_per_reply(self, session: AsyncSession) -> None:
        _, (reply,) = await _replies(session, 1)
        session.add(_letter(reply, Kind.CLARIFY))
        await session.flush()

        with pytest.raises(IntegrityError, match="reply_id"):
            async with session.begin_nested():
                session.add(_letter(reply, Kind.TIMER))
                await session.flush()

    async def test_a_new_row_waits_for_its_term(self, session: AsyncSession) -> None:
        _, (reply,) = await _replies(session, 1)
        row = _letter(reply, Kind.TIMER)
        session.add(row)
        await session.flush()

        assert (row.state, row.message_id, row.decided_at) == (State.PENDING, None, None)


class TestLinks:
    async def test_the_row_goes_with_its_reply_and_the_letter_only_loses_its_link(
        self, session: AsyncSession
    ) -> None:
        letter, (reply,) = await _replies(session, 1)
        session.add(_letter(reply, Kind.CLARIFY, state=State.LETTER, message_id=letter.id))
        await session.flush()

        await session.execute(delete(MessageModel).where(MessageModel.id == letter.id))
        kept = await session.scalar(
            select(LeadLetterModel.message_id).where(LeadLetterModel.reply_id == reply.id)
        )
        await session.execute(delete(ReplyModel).where(ReplyModel.id == reply.id))
        left = await session.scalar(select(LeadLetterModel.id))

        assert (kept, left) == (None, None)


@pytest.mark.parametrize(
    ("column", "words"),
    [
        (LeadLetterModel.__table__.c.kind, Kind),
        (LeadLetterModel.__table__.c.state, State),
        (ReplyModel.__table__.c.decision, ReplyDecision),
    ],
    ids=["вид", "состояние", "решение лида"],
)
def test_every_word_fits_its_string_column(column: Column[str], words: type[StrEnum]) -> None:
    """Колонки — строки, а не тип базы: новое слово — строка кода, без миграции. Уместиться в
    колонку оно обязано."""
    assert max(len(word.value) for word in words) <= column.type.length


# --- ревизия ---------------------------------------------------------------------------------


def _table(connection: Connection) -> bool:
    found = connection.execute(text("SELECT to_regclass('lead_letters') IS NOT NULL"))
    return bool(found.scalar())


def _down_and_up(connection: Connection) -> tuple[bool, bool]:
    """Ревизия вниз и вверх на соединении теста: иначе файл ревизии впервые исполнился бы на
    выкатке."""
    migration = load_migration(REVISION)
    with Operations.context(MigrationContext.configure(connection)):
        migration.downgrade()
        down = _table(connection)
        migration.upgrade()
    return down, _table(connection)


async def test_the_revision_goes_down_and_up_and_down_frees_only_the_model_marks(
    session: AsyncSession,
) -> None:
    _, replies = await _replies(session, 5)
    marks = [
        (ReplyDecision.CLARIFIED, MODEL_BY),
        (ReplyDecision.TIMER, MODEL_BY),
        (ReplyDecision.REFUSED, MODEL_BY),
        (ReplyDecision.REFUSED, PERSON),
        (None, PERSON),
    ]
    for reply, (decision, by) in zip(replies, marks, strict=True):
        reply.decision, reply.reviewed_by, reply.reviewed_at = decision, by, NOW - timedelta(days=1)
    session.add(_letter(replies[1], Kind.TIMER))
    await session.flush()
    connection = await session.connection()

    down, up = await connection.run_sync(_down_and_up)
    left = await session.execute(
        select(ReplyModel.decision, ReplyModel.reviewed_by, ReplyModel.reviewed_at.is_not(None))
        .where(ReplyModel.id.in_([reply.id for reply in replies]))
        .order_by(ReplyModel.id)
    )

    assert (down, up) == (False, True)
    assert [tuple(row) for row in left] == [
        (None, None, False),
        (None, None, False),
        (ReplyDecision.REFUSED, MODEL_BY, True),
        (ReplyDecision.REFUSED, PERSON, True),
        (None, PERSON, True),
    ]
