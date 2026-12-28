"""Захват добивки в PostgreSQL и совместимость прежних импортов после разделения."""

from __future__ import annotations

from importlib import import_module

import pytest
from backend.features.letters import followup_pace, followups
from backend.features.outreach import followup_caps
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession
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


async def test_empty_hourly_history(session: AsyncSession) -> None:
    assert await followup_caps.hourly_history(session, DUE, set()) == {}
