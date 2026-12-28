"""Срез по нишам на синтетических строках штатной тестовой базы продаж."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from backend.features.core.domain import MessageStatus, ReplyKind
from backend.features.sales.models import LeadStatus, SalesLeadModel
from backend.features.sales.niche_totals import niche_totals
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession
from tests.test_sales_weekly_rows import WeekRows

CUT = datetime(2026, 12, 22, 21, tzinfo=UTC)
TICK = timedelta(microseconds=1)
BEFORE = CUT - TICK
AFTER = CUT + TICK
OLD = CUT - timedelta(days=3)
ZERO = (0, 0, 0, 0, 0, 0)


async def test_one_read_with_two_parameters_and_empty_hypothesis(session: AsyncSession) -> None:
    rows = WeekRows(session)
    empty = await rows.hypothesis("пустая")
    loaded = await rows.hypothesis("без диалога")
    await rows.loaded(loaded, "lead@load.example.test", at=BEFORE, status=LeadStatus.NEW)
    connection = (await session.connection()).sync_connection
    calls: list[tuple[str, int]] = []

    def record(
        conn: Any, cursor: Any, statement: str, parameters: Any, context: Any, executemany: bool
    ) -> None:
        calls.append((statement, len(parameters)))

    event.listen(connection, "before_cursor_execute", record)
    try:
        found = await niche_totals(session, CUT, [])
    finally:
        event.remove(connection, "before_cursor_execute", record)

    assert found == [ZERO, (empty, 0, 0, 0, 0, 0), (loaded, 1, 0, 0, 0, 0)]
    assert all(type(value) is int for row in found for value in row)
    [(statement, parameter_count)] = calls
    sql = statement.upper().split()
    assert sql[0] in {"WITH", "SELECT"}
    assert "SELECT" in sql
    assert not {"INSERT", "UPDATE", "DELETE", "MERGE", "TRUNCATE"}.intersection(sql)
    assert parameter_count == 2
    assert "TEXT[]" in statement.upper()


@pytest.mark.parametrize("at", [CUT, AFTER])
async def test_cutoff_applies_independently_to_each_event(
    session: AsyncSession, at: datetime
) -> None:
    rows = WeekRows(session)
    niche = await rows.hypothesis("граница")
    await rows.loaded(niche, "new@new.example.test", at=at, status=LeadStatus.NEW)
    late_send = await rows.lead(niche, "send@send.example.test", at=OLD)
    message = await rows.letter(late_send, step=0, status=MessageStatus.SENT, at=at)
    message.created_at = OLD
    late_reply = await rows.lead(niche, "reply@reply.example.test", at=OLD)
    await rows.letter(late_reply, step=0, status=MessageStatus.DELIVERED, at=BEFORE)
    await rows.reply(late_reply, ReplyKind.HUMAN, at=at)
    late_transfer = await rows.lead(niche, "hand@hand.example.test", at=OLD)
    await rows.letter(late_transfer, step=0, status=MessageStatus.SENT, at=OLD)
    await rows.reply(late_transfer, ReplyKind.HUMAN, at=BEFORE)
    transfer = await rows.hand_off(late_transfer, at=at)
    transfer.kommo_lead_id = 71
    early = await rows.lead(niche, "early@early.example.test", at=OLD)
    await rows.letter(early, step=0, status=MessageStatus.SENT, at=OLD)
    await rows.reply(early, ReplyKind.HUMAN, at=OLD)
    handed = await rows.hand_off(early, at=BEFORE)
    handed.kommo_lead_id = 71
    await session.flush()

    assert await niche_totals(session) == [ZERO, (niche, 4, 3, 2, 1, 1)]
    assert await niche_totals(session, at + TICK, []) == [
        (0, 0, 0, 0, 0, 1),
        (niche, 5, 4, 3, 2, 1),
    ]


async def test_first_letters_and_people_are_counted_separately(session: AsyncSession) -> None:
    rows = WeekRows(session)
    niche = await rows.hypothesis("переписка")
    talk = await rows.lead(niche, "talk@talk.example.test", at=OLD)
    await rows.letter(talk, step=0, status=MessageStatus.DELIVERED, at=OLD)
    await rows.letter(talk, step=1, status=MessageStatus.SENT, at=OLD)
    reply = await rows.reply(talk, ReplyKind.HUMAN, at=OLD)
    await rows.reply(talk, ReplyKind.HUMAN, at=BEFORE)
    await rows.letter(talk, step=0, status=MessageStatus.SENT, at=BEFORE, answers=reply)
    await rows.hand_off(talk, at=BEFORE)
    auto = await rows.lead(niche, "auto@auto.example.test", at=OLD)
    await rows.letter(auto, step=0, status=MessageStatus.SENT, at=OLD)
    await rows.reply(auto, ReplyKind.AUTO_REPLY, at=BEFORE)
    bounce = await rows.lead(niche, "bad@bad.example.test", at=OLD)
    await rows.letter(bounce, step=0, status=MessageStatus.BOUNCED, at=OLD)
    await rows.reply(bounce, ReplyKind.BOUNCE, at=BEFORE)
    stop = await rows.lead(niche, "stop@stop.example.test", at=OLD)
    letter = await rows.letter(stop, step=0, status=MessageStatus.SENT, at=OLD)
    letter.sent_at = None
    await rows.reply(stop, ReplyKind.UNSUBSCRIBE, at=BEFORE)
    waiting = await rows.lead(niche, "wait@wait.example.test", at=OLD)
    await rows.letter(waiting, step=0, status=MessageStatus.QUEUED, at=OLD)
    await session.flush()

    assert await niche_totals(session, CUT, []) == [ZERO, (niche, 5, 4, 2, 1, 0)]


async def test_distinct_deals_within_and_across_hypotheses(session: AsyncSession) -> None:
    rows = WeekRows(session)
    first = await rows.hypothesis("первая")
    second = await rows.hypothesis("вторая")
    for index, (niche, deal) in enumerate(
        [
            (first, 11),
            (first, 11),
            (first, 11),
            (first, 22),
            (second, 22),
            (second, 33),
            (first, None),
            (second, None),
        ]
    ):
        lead = await rows.lead(niche, f"lead{index}@deal{index}.example.test", at=OLD)
        transfer = await rows.hand_off(lead, at=BEFORE)
        transfer.kommo_lead_id = deal
    await session.flush()

    assert await niche_totals(session, CUT, []) == [
        (0, 0, 0, 0, 0, 2),
        (first, 5, 0, 0, 5, 2),
        (second, 3, 0, 0, 3, 2),
    ]


async def test_own_mailbox_is_excluded_before_all_counts(session: AsyncSession) -> None:
    rows = WeekRows(session)
    first = await rows.hypothesis("обычная")
    second = await rows.hypothesis("только проба")
    real = await rows.lead(first, "real@boxes.example.test", at=OLD)
    probe = await rows.lead(second, "probe@boxes.example.test", at=OLD)
    stored = await session.get(SalesLeadModel, probe.lead_id)
    assert stored is not None
    stored.email = "  ProBe@boxes.example.test  "
    for lead in (real, probe):
        await rows.letter(lead, step=0, status=MessageStatus.SENT, at=OLD)
        await rows.reply(lead, ReplyKind.HUMAN, at=OLD)
        transfer = await rows.hand_off(lead, at=BEFORE)
        transfer.kommo_lead_id = 81
    await session.flush()

    own = ["unused@boxes.example.test", " PROBE@BOXES.example.test "]
    assert await niche_totals(session, CUT, own) == [
        ZERO,
        (first, 1, 1, 1, 1, 1),
        (second, 0, 0, 0, 0, 0),
    ]
    assert await niche_totals(session, CUT, []) == [
        (0, 0, 0, 0, 0, 1),
        (first, 1, 1, 1, 1, 1),
        (second, 1, 1, 1, 1, 1),
    ]
