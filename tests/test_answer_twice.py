"""Повтор ответа после отказа почты не переписывает уже отправленный текст."""

from __future__ import annotations

import pytest
from backend.features.core.domain import MessageStatus, ReplyKind
from backend.features.core.models.outreach import MessageModel, ReplyModel
from backend.features.letters import answers
from backend.features.letters.sending import SendError, Sending
from sqlalchemy import select
from tests.committed_db import committed_sessions
from tests.test_followups import NOW, _chain_start
from tests.test_thread_answer import Recording
from tests.thread_letters import Refusing


@pytest.mark.usefixtures("filled_legal")
async def test_stale_answer_cannot_rewrite_the_sent_letter() -> None:
    """Один запрос прочёл очередь, другой успел отправить исправленный ответ."""
    async with committed_sessions() as factory, factory() as slow, factory() as fast:
        first, _ = await _chain_start(slow)
        thread_id = first.thread_id
        assert thread_id is not None
        reply = ReplyModel(
            thread_id=thread_id,
            kind=ReplyKind.HUMAN,
            from_email="editor@donor.example.test",
            raw_body="Which topic?",
            subject="Topic",
        )
        slow.add(reply)
        await slow.commit()
        reply_id = reply.id
        with pytest.raises(SendError, match="Платформа отказала"):
            await answers.answer_reply(
                slow,
                Sending(slow, Refusing(), now=NOW),
                thread_id=thread_id,
                reply_id=reply_id,
                body="Draft answer",
                author_id=None,
            )

        found = await answers._context(slow, thread_id=thread_id, reply_id=reply_id)
        waiting = await answers._queued_answer(slow, found)
        assert waiting is not None
        assert waiting.status is MessageStatus.QUEUED
        letter_id = waiting.id
        transport = Recording()
        outcome = await answers.answer_reply(
            fast,
            Sending(fast, transport, now=NOW),
            thread_id=thread_id,
            reply_id=reply_id,
            body="Final answer",
            author_id=None,
        )
        assert outcome.message_id == letter_id
        [outgoing] = transport.seen
        assert outgoing.body == "Final answer"

        with pytest.raises(answers.AnswerRefusedError, match="уже ответили"):
            await answers._materialize(slow, found, "Late replacement", waiting)
        await slow.commit()
        rows = await fast.scalars(
            select(MessageModel)
            .where(MessageModel.answers_reply_id == reply_id)
            .execution_options(populate_existing=True)
        )
        [saved] = rows.all()
        assert saved.id == letter_id
        assert saved.status is MessageStatus.SENT
        assert saved.body == outgoing.body
        assert saved.internet_message_id == outgoing.internet_message_id
        assert transport.seen == [outgoing]
