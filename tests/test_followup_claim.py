"""Захват добивки в PostgreSQL и совместимость прежних импортов после разделения."""

from __future__ import annotations

import logging
from datetime import timedelta
from importlib import import_module

import pytest
from backend.features.core.domain import MessageStatus
from backend.features.core.models.outreach import MessageModel
from backend.features.letters import followup_pace, followups, unknown_outcome
from backend.features.letters.transport import Outgoing, TransportError
from backend.features.outreach import followup_caps
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession
from tests.committed_db import committed_sessions
from tests.test_followups import _chain_start
from tests.test_followups_pace import DUE


def test_followup_exports() -> None:
    claim = import_module("backend.features.letters.followup_claim")
    rules = import_module("backend.features.letters.followup_rules")
    hourly = import_module("backend.features.outreach.hourly_history")
    assert followups.Claimed is claim.Claimed
    assert followups.FollowupError is claim.FollowupError
    assert followup_pace.Rest is rules.Rest
    assert followup_pace.Rules is rules.Rules
    assert followup_pace.Gaps is rules.Gaps
    assert followup_caps.this_hour_of is hourly.this_hour_of
    assert followup_caps.hourly_history is hourly.hourly_history
    assert followup_caps.in_hourly_lane is hourly.in_hourly_lane


@pytest.mark.usefixtures("filled_legal")
async def test_claim_selects_and_clears_the_due_date_in_one_statement(
    session: AsyncSession,
) -> None:
    letter, _ = await _chain_start(session, followup_days=[1, 1])
    connection = (await session.connection()).sync_connection
    statements: list[str] = []

    def record(_conn: object, _cursor: object, statement: str, *_args: object) -> None:
        statements.append(" ".join(statement.upper().split()))

    event.listen(connection, "before_cursor_execute", record)
    try:
        chain = followups.Chain(session, now=DUE)
        claimed = await chain.claim()
        assert claimed is not None
        assert claimed.previous_id == letter.id
        assert statements[0].startswith("UPDATE ")
        assert "NEXT_ACTION_AT" in statements[0]
        assert "SELECT " in statements[0]
        assert "FOR UPDATE SKIP LOCKED" in statements[0]
        assert "RETURNING " in statements[0]
        assert sum("SKIP LOCKED" in sql for sql in statements) == 1
        statements.clear()
        assert await chain.claim() is None
        assert len(statements) == 1
        assert "FOR UPDATE SKIP LOCKED" in statements[0]
    finally:
        event.remove(connection, "before_cursor_execute", record)
    await session.refresh(letter)
    assert letter.next_action_at is None


@pytest.mark.usefixtures("filled_legal")
async def test_only_the_current_claim_can_restore_the_due_date_once() -> None:
    """Прежний проход не сдвигает срок и не возвращает его после нового захвата."""
    async with committed_sessions() as factory, factory() as worker, factory() as other:
        first, _ = await _chain_start(worker, followup_days=[1, 2])
        chain = followups.Chain(worker, now=DUE)
        original = await chain.claim()
        assert original is not None
        assert original.previous_id == first.id
        await worker.commit()
        delay = timedelta(hours=1)
        await chain.restore(original, delay=delay)
        await worker.commit()
        await chain.restore(original, delay=delay * 2)
        await worker.commit()
        await worker.refresh(first)
        assert first.next_action_at == DUE + delay

        later = followups.Chain(other, now=DUE + delay)
        current = await later.claim()
        assert current is not None
        assert current.previous_id == first.id
        await other.commit()
        await chain.restore(original, delay=delay * 3)
        await worker.commit()
        await worker.refresh(first)
        assert first.next_action_at is None
        await later.restore(current, delay=delay)
        await other.commit()
        await worker.refresh(first)
        assert first.next_action_at == DUE + delay * 2


@pytest.mark.usefixtures("filled_legal")
async def test_confirmed_followup_is_not_postponed_by_a_late_refusal() -> None:
    """Событие платформы назначило следующий срок до отказа первой передаче."""
    async with committed_sessions() as factory, factory() as worker, factory() as other:
        first, _ = await _chain_start(worker, followup_days=[1, 2])
        handed: list[int] = []

        class Confirmed:
            name = "confirmed"
            real = False

            async def send(self, outgoing: Outgoing) -> str:
                handed.append(outgoing.message_id)
                letter = await other.get(MessageModel, outgoing.message_id)
                assert letter is not None
                assert letter.status is MessageStatus.SENDING
                assert await unknown_outcome.settle_by_event(other, letter, kind="processed", at=DUE)
                await other.commit()
                raise TransportError("Запоздалый отказ")

        report = await followups.send_due(worker, transport=Confirmed(), limit=1, now=DUE)
        await worker.refresh(first)
        assert first.next_action_at is None
        assert report.postponed == 0
        rows = await worker.scalars(
            select(MessageModel)
            .where(MessageModel.thread_id == first.thread_id, MessageModel.step == 1)
            .execution_options(populate_existing=True)
        )
        [followup] = rows.all()
        assert handed == [followup.id]
        assert followup.status is MessageStatus.SENT
        assert followup.failure_reason is None
        assert followup.sent_at is not None
        assert followup.next_action_at == followup.sent_at + timedelta(days=2)


async def test_empty_hourly_history(session: AsyncSession) -> None:
    assert await followup_caps.hourly_history(session, DUE, set()) == {}


async def test_missing_domain_refuses_followup(session: AsyncSession) -> None:
    """Для отсутствующего домена отказ называет номер и причину."""
    claim = import_module("backend.features.letters.followup_claim")
    with pytest.raises(followups.FollowupError, match="У домена №-1 нет имени") as exc:
        await claim._host(session, -1)
    assert "добивку некому адресовать" in str(exc.value)


@pytest.mark.usefixtures("filled_legal")
async def test_claim_without_message_id_warns_and_keeps_the_step(
    session: AsyncSession, caplog: pytest.LogCaptureFixture
) -> None:
    """Первое письмо без Message-ID допускает добивку с предупреждением."""
    host = "no-anchor.example.test"
    letter, _ = await _chain_start(session, host=host, followup_days=[1, 1])
    letter.internet_message_id = None
    await session.flush()
    caplog.clear()
    chain = followups.Chain(session, now=DUE)
    with caplog.at_level(logging.WARNING, logger=followups.__name__):
        claimed = await chain.claim()

    assert claimed is not None
    assert claimed.previous_id == letter.id
    assert claimed.thread_id == letter.thread_id
    assert claimed.step == 1
    assert claimed.anchor is None
    assert claimed.host == host
    [warning] = [record for record in caplog.records if record.name == followups.__name__]
    assert warning.levelno == logging.WARNING
    assert host in warning.getMessage()
    assert "нет своего Message-ID" in warning.getMessage()
    assert "добивка уйдёт без заголовков цепочки" in warning.getMessage()
    await session.refresh(letter)
    assert letter.next_action_at is None
    assert await chain.claim() is None


@pytest.mark.parametrize("box", [None, 2])
def test_rest_ignores_missing_and_unpaced_boxes(box: int | None) -> None:
    """Удалённый и неучаствующий ящики не получают паузу и не меняют чужую."""
    gaps = followup_pace.gaps(10)
    rest = followup_pace.Rest(gaps, paced=frozenset({1}))
    rest.took(1, 101, DUE)
    expected = {1: DUE + gaps.after(1, 101)}
    assert rest.until == expected

    rest.took(box, 102, DUE)

    assert rest.until == expected
    assert rest.busy(DUE) == expected
    assert rest.paced == frozenset({1})
