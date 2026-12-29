"""Добивка после захвата срока и изменения переписки другой сессией."""

from __future__ import annotations

from datetime import timedelta

import pytest
from backend.features.core.domain import MessageStatus, ReplyKind, ThreadStatus
from backend.features.core.models.outreach import MessageModel, ReplyModel, ThreadModel
from backend.features.letters import compose, followups
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession
from tests.committed_db import committed_sessions
from tests.test_followups import NOW, _chain_start
from tests.test_send_race import CountingTransport

DUE = NOW + timedelta(days=2)
DELAY = timedelta(hours=1)


async def _change(session: AsyncSession, thread_id: int, change: str) -> None:
    """Ответ оставляет статус открытым, чтобы отдельно проверить поиск по переписке."""
    thread = await session.get(ThreadModel, thread_id)
    assert thread is not None
    assert thread.status is ThreadStatus.OPEN
    if change == "closed":
        thread.status = ThreadStatus.CLOSED
    elif change != "open":
        session.add(
            ReplyModel(
                thread_id=thread_id,
                kind=ReplyKind(change),
                from_email="colleague@donor.example.test",
                raw_body="Synthetic reply",
            )
        )
    await session.commit()


@pytest.mark.usefixtures("filled_legal")
@pytest.mark.parametrize("change", ["closed", "human", "unsubscribe", "open", "auto_reply"])
async def test_restore_checks_the_thread_in_one_update(change: str) -> None:
    async with committed_sessions() as factory, factory() as worker, factory() as other:
        first, _ = await _chain_start(worker, followup_days=[1, 2])
        chain = followups.Chain(worker, now=DUE)
        claimed = await chain.claim()
        assert claimed is not None
        assert claimed.previous_id == first.id
        assert claimed.thread_id is not None
        await worker.commit()
        await _change(other, claimed.thread_id, change)
        link = (await worker.connection()).sync_connection
        statements: list[str] = []

        def record(_conn: object, _cursor: object, statement: str, *_args: object) -> None:
            statements.append(" ".join(statement.upper().split()))

        event.listen(link, "before_cursor_execute", record)
        try:
            await chain.restore(claimed, delay=DELAY)
        finally:
            event.remove(link, "before_cursor_execute", record)
        await worker.commit()
        await other.refresh(await _previous(other, claimed.previous_id))
        saved = await _previous(other, claimed.previous_id)
        expected = DUE + DELAY if change in {"open", "auto_reply"} else None
        assert saved.next_action_at == expected
        assert len(statements) == 1
        assert statements[0].startswith("UPDATE ")
        assert "THREADS" in statements[0]
        assert "REPLIES" in statements[0]


async def _previous(session: AsyncSession, letter_id: int) -> MessageModel:
    saved = await session.get(MessageModel, letter_id, populate_existing=True)
    assert saved is not None
    return saved


@pytest.mark.usefixtures("filled_legal")
@pytest.mark.parametrize("change", ["closed", "human", "unsubscribe"])
@pytest.mark.parametrize("during", ["compose", "materialize"])
async def test_late_change_prevents_handing_over_the_followup(
    change: str, during: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with committed_sessions() as factory, factory() as worker, factory() as other:
        first, _ = await _chain_start(worker, followup_days=[1, 2])
        thread_id = first.thread_id
        assert thread_id is not None
        previous_id = first.id
        await worker.commit()
        transport = CountingTransport()
        original_compose = followups.Chain.compose_letter
        original_materialize = followups.Chain.materialize
        changed: list[int] = []

        async def change_after_claim(claimed: followups.Claimed) -> None:
            assert claimed.previous_id == previous_id
            previous = await _previous(other, previous_id)
            assert previous.next_action_at is None
            await _change(other, thread_id, change)
            changed.append(previous_id)

        async def compose_then_change(
            self: followups.Chain, claimed: followups.Claimed
        ) -> compose.Letter:
            letter = await original_compose(self, claimed)
            await change_after_claim(claimed)
            return letter

        async def materialize_then_change(
            self: followups.Chain, claimed: followups.Claimed, letter: compose.Letter
        ) -> MessageModel:
            message = await original_materialize(self, claimed, letter)
            await change_after_claim(claimed)
            return message

        if during == "compose":
            monkeypatch.setattr(followups.Chain, "compose_letter", compose_then_change)
        else:
            monkeypatch.setattr(followups.Chain, "materialize", materialize_then_change)

        report = await followups.send_due(worker, transport=transport, limit=1, now=DUE)

        assert changed == [previous_id]
        assert transport.handed == []
        assert (report.sent, report.postponed, report.stopped) == (0, 0, 1)
        assert (await _previous(other, previous_id)).next_action_at is None
        steps = await other.scalars(
            select(MessageModel.status).where(
                MessageModel.thread_id == thread_id, MessageModel.step == 1
            )
        )
        assert list(steps) == ([] if during == "compose" else [MessageStatus.STOPPED])
