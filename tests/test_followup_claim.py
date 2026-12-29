"""Захват добивки в PostgreSQL и совместимость прежних импортов после разделения."""

from __future__ import annotations

import logging
from datetime import timedelta
from importlib import import_module

import pytest
from backend.features.core.domain import MessageStatus
from backend.features.core.models.outreach import MessageModel
from backend.features.core.stages import SalesNotConnectedError
from backend.features.letters import compose, followup_pace, followups, unknown_outcome
from backend.features.letters.transport import Outgoing, TransportError
from backend.features.outreach import followup_caps
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession
from tests.committed_db import committed_sessions
from tests.test_followups import _chain_start
from tests.test_followups_pace import DUE
from tests.test_send_race import CountingTransport
from tests.thread_letters import Refusing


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
async def test_confirmed_followup_is_not_postponed_by_a_late_refusal(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Событие платформы назначило следующий срок до отказа первой передаче."""
    async with committed_sessions() as factory, factory() as worker, factory() as other:
        first, _ = await _chain_start(worker, followup_days=[1, 2])
        second, _ = await _chain_start(worker, host="second.example.test", followup_days=[1, 2])
        second_due = second.next_action_at
        assert second_due is not None
        assert second_due <= DUE
        assert first.next_action_at == second_due
        await worker.commit()
        handed: list[int] = []

        class Confirmed:
            name = "confirmed"
            real = False

            async def send(self, outgoing: Outgoing) -> str:
                handed.append(outgoing.message_id)
                letter = await other.get(MessageModel, outgoing.message_id)
                assert letter is not None
                assert letter.status is MessageStatus.SENDING
                settled = await unknown_outcome.settle_by_event(
                    other, letter, kind="processed", at=DUE
                )
                assert settled
                await other.commit()
                raise TransportError("Запоздалый отказ")

        caplog.clear()
        with caplog.at_level(logging.INFO, logger=followups.__name__):
            report = await followups.send_due(worker, transport=Confirmed(), limit=1, now=DUE)
        [entry] = [record for record in caplog.records if record.name == followups.__name__]
        assert entry.funcName == "_deliver"
        assert entry.levelno == logging.INFO
        assert "шаг или срок уже изменён" in entry.getMessage()
        await worker.refresh(first)
        await worker.refresh(second)
        assert first.next_action_at is None
        assert report.postponed == 0
        assert report.handed == 1
        assert report.refused == 1
        assert second.next_action_at == second_due
        assert len(handed) == 1
        untouched = await worker.scalar(
            select(MessageModel.id).where(
                MessageModel.thread_id == second.thread_id, MessageModel.step == 1
            )
        )
        assert untouched is None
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


@pytest.mark.usefixtures("filled_legal")
async def test_current_refusal_counts_once_and_restores_the_due_date(
    session: AsyncSession, caplog: pytest.LogCaptureFixture
) -> None:
    """Обычный отказ учитывается в лимите и возвращает срок своей цепочке."""
    first, _ = await _chain_start(session, followup_days=[1, 2])
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=followups.__name__):
        report = await followups.send_due(session, transport=Refusing(), limit=1, now=DUE)

    [entry] = [record for record in caplog.records if record.name == followups.__name__]
    assert entry.funcName == "_deliver"
    assert entry.levelno == logging.WARNING
    assert "отложена" in entry.getMessage()
    assert (report.handed, report.refused, report.postponed) == (1, 1, 1)
    await session.refresh(first)
    assert first.next_action_at == DUE + followup_pace.POSTPONE
    waiting = await session.scalar(select(MessageModel).where(MessageModel.step == 1))
    assert waiting is not None
    assert waiting.status is MessageStatus.QUEUED
    assert waiting.failure_reason is not None
    assert "почта отказала" in waiting.failure_reason


@pytest.mark.usefixtures("filled_legal")
async def test_sales_unavailable_before_materialization_restores_due_once(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Продажи недоступны при сборке текста после захвата срока, до создания добивки."""
    first, _ = await _chain_start(session, followup_days=[1, 2])
    previous_id = first.id
    thread_id = first.thread_id
    assert thread_id is not None
    claims: list[followups.Claimed] = []
    transport = CountingTransport()

    async def unavailable(self: followups.Chain, claimed: followups.Claimed) -> compose.Letter:
        assert claimed.previous_id == previous_id
        assert claimed.thread_id == thread_id
        await session.refresh(first)
        assert first.next_action_at is None
        claims.append(claimed)
        raise SalesNotConnectedError("Продажи временно недоступны")

    monkeypatch.setattr(followups.Chain, "compose_letter", unavailable)
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=followups.__name__):
        report = await followups.send_due(session, transport=transport, limit=1, now=DUE)

    [claimed] = claims
    [entry] = [record for record in caplog.records if record.name == followups.__name__]
    assert entry.funcName == "_deliver"
    assert entry.levelno == logging.WARNING
    assert "отложена" in entry.getMessage()
    assert "Продажи временно недоступны" in entry.getMessage()
    assert (report.postponed, report.stopped, report.refused) == (1, 0, 0)
    assert (report.handed, report.sent, report.unknown) == (0, 0, 0)
    assert transport.handed == []
    await session.refresh(first)
    expected = DUE + followup_pace.POSTPONE
    assert first.next_action_at == expected
    chain = followups.Chain(session, now=DUE)
    assert not await chain.restore(claimed, delay=followup_pace.POSTPONE * 2)
    await session.commit()
    await session.refresh(first)
    assert first.next_action_at == expected
    steps = await session.scalars(
        select(MessageModel.step).where(MessageModel.thread_id == thread_id)
    )
    assert list(steps) == [0]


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
