"""Добивка после прерывания между фиксацией очереди и вызовом отправки."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest
from backend.config import sales as sales_cfg
from backend.features.core.domain import MessageStatus
from backend.features.core.models.outreach import MessageModel
from backend.features.letters import followups
from backend.features.letters.sending import Sending
from backend.features.sales import autosend_window, resume_day, resume_queue, resume_reasons
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from tests import test_sales_resume_queue as cli
from tests import test_sales_resume_rows as sample
from tests import test_sales_send as send
from tests import test_sales_send_world as w


class FollowupInterruptedError(RuntimeError):
    """Процесс остановился до передачи письма транспорту."""


async def _interrupt(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> MessageModel:
    source = send._transports()

    async def stop(self: Sending, message_id: int, **kwargs: object) -> None:
        raise FollowupInterruptedError(message_id)

    with monkeypatch.context() as patch:
        patch.setattr(Sending, "send", stop)
        with pytest.raises(FollowupInterruptedError) as stopped:
            await followups.send_due(session, transport=source, limit=5, now=send.FIRST_DUE)
    assert not send._seen(source)
    message = await session.get(MessageModel, stopped.value.args[0])
    assert message is not None
    assert message.status is MessageStatus.QUEUED
    assert message.step == 1
    assert message.sent_at is None
    return message


async def test_interrupted_followup_needs_manual_review(
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    world = await w.world(session, monkeypatch)
    monkeypatch.setattr(sales_cfg, "AUTOSEND", True)
    _, letters = await send._first_sent(session, world, send.JANE, send.OLGA)
    ghost = await _interrupt(session, monkeypatch)
    [previous] = [letter for letter in letters if letter.thread_id == ghost.thread_id]
    [ordinary] = [letter for letter in letters if letter.thread_id != ghost.thread_id]
    await session.refresh(previous)
    await session.refresh(ordinary)
    assert previous.next_action_at is None
    assert ordinary.next_action_at == w.NOW + timedelta(days=3)
    assert ghost.thread_id is not None
    lead = await send._lead_of(session, ordinary)
    now = send.FIRST_DUE
    before = await sample._snapshot(session)

    decisions = await resume_reasons.reasons(session, now=now)
    assert len(decisions) == 2
    by_id = {item.row.message_id: item for item in decisions}
    assert set(by_id) == {ghost.id, ordinary.id}
    manual = by_id[ghost.id]
    assert manual.reason.value == "нужна ручная сверка"
    assert manual.row.manual_thread_id == ghost.thread_id
    assert manual.row.step == ghost.step
    assert manual.row.due_at == ghost.created_at
    assert f"№{ghost.thread_id}" in manual.next_step
    ready = by_id[ordinary.id]
    assert ready.reason is resume_reasons.Reason.READY
    assert ready.row.step == 1
    assert ready.row.due_at == ordinary.next_action_at
    assert ready.row.manual_thread_id is None
    day = await resume_day.plan(session, now=now, decisions=decisions)
    assert day.blocked is None
    assert (day.first, day.followups) == (0, 1)
    assert [item.row.message_id for item in day.letters] == [ordinary.id]
    assert (await autosend_window.in_window(session, now)).ids == ()

    path = tmp_path / "interrupted.csv"
    resume_queue._write_csv(path, decisions)
    resume_queue._screen(decisions, day)
    rows = cli._rows(path)
    assert len(rows) == 2
    [record] = [row for row in rows if row[4] == "нужна ручная сверка"]
    assert record[0] == str(ghost.id)
    assert record[3] == "1"
    assert f"№{ghost.thread_id}" in record[6]
    output = capsys.readouterr().out
    assert output.count("нужна ручная сверка") == 1
    assert f"№{ghost.thread_id}" in output
    assert "Готово — 1" in output
    assert "Первый день — первых 0, добивок 1" in output
    assert await resume_reasons.reasons(session, now=now) == decisions
    assert await sample._snapshot(session) == before
    assert not session.dirty

    source = send._transports()
    report = await followups.send_due(session, transport=source, limit=5, now=now)
    assert report.sent == 1
    later = await followups.send_due(
        session, transport=source, limit=5, now=now + send.AFTER_THE_PAUSE
    )
    assert later.handed == 0
    assert [outgoing.to for outgoing in send._seen(source)] == [lead.email]
    await session.refresh(previous)
    await session.refresh(ghost)
    assert previous.next_action_at is None
    assert ghost.status is MessageStatus.QUEUED
    assert ghost.sent_at is None
    found = await session.scalars(
        select(MessageModel.id).where(
            MessageModel.thread_id == ghost.thread_id, MessageModel.step == ghost.step
        )
    )
    assert list(found) == [ghost.id]


async def test_restored_deadline_keeps_one_ordinary_followup(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = await w.world(session, monkeypatch)
    _, [previous] = await send._first_sent(session, world)
    ghost = await _interrupt(session, monkeypatch)
    now = send.FIRST_DUE
    [manual] = await resume_reasons.reasons(session, now=now)
    assert manual.row.message_id == ghost.id
    assert manual.reason.value == "нужна ручная сверка"
    assert (await resume_day.plan(session, now=now)).followups == 0

    previous.next_action_at = now + followups.POSTPONE
    await session.flush()
    [ordinary] = await resume_reasons.reasons(session, now=now)
    assert ordinary.reason is resume_reasons.Reason.READY
    assert ordinary.row.message_id == previous.id
    assert ordinary.row.due_at == previous.next_action_at
    assert ordinary.row.step == ghost.step
    assert ordinary.row.manual_thread_id is None
