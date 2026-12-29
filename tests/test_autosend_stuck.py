"""Последнее письмо с неизвестным исходом держит только свою очередь."""

from __future__ import annotations

from datetime import timedelta

import pytest
from backend.features.core.domain import MessageStatus, Stage
from backend.features.letters import autosend, autosend_alarm, unknown_outcome
from backend.features.letters.transport import NullTransport
from sqlalchemy.ext.asyncio import AsyncSession
from tests.test_letters_autosend import (
    WEDNESDAY_NOON,
    _donor_in,
    _now,
    _office_hours,
    _started,
    _statuses,
)
from tests.test_letters_send_queue import Silent, _queue
from tests.test_letters_unknown_outcome import _sending_offer
from tests.thread_letters import stuck_first


@pytest.mark.usefixtures("filled_legal")
async def test_last_unanswered_letter_alarms_once_until_resolved(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """После обрыва нет ожидающих писем, но исход последнего ещё неизвестен."""
    notices: list[str] = []

    async def alert(text: str) -> bool:
        notices.append(text)
        return True

    monkeypatch.setattr(autosend_alarm, "send_alert", alert)
    _office_hours(monkeypatch)
    await _queue(session, 1)
    await _donor_in(session, "de")
    mode = await _started(session)
    watch = autosend_alarm.Watch()
    title = autosend_alarm.title_of(mode.stage, mode.audience)
    broken = await autosend.run(session, Silent(), mode, now=WEDNESDAY_NOON)
    await session.commit()
    letter_id = mode.unsure_id
    assert letter_id is not None
    assert broken.stall is not None
    assert await _statuses(session) == [MessageStatus.SENDING]
    start = _now()
    await watch.see(mode.id, title, broken.stall, start)
    assert notices == []

    for minutes in (1, 14, 16, 60):
        now = start + timedelta(minutes=minutes)
        passed = await autosend.run(session, NullTransport(), mode, now=now)
        await session.commit()
        assert mode.stopped_at is None
        assert mode.unsure_id == letter_id
        assert passed.state.startswith(f"проход стоит: исход письма №{letter_id} неизвестен")
        assert passed.stall == passed.state
        await watch.see(mode.id, title, passed.stall, now)
        assert len(notices) == (0 if minutes < 15 else 1)

    assert notices[0].startswith(f"тревога: {title}")
    assert f"исход письма №{letter_id} неизвестен" in notices[0]
    assert await _statuses(session) == [MessageStatus.SENDING]
    resolved_at = start + timedelta(minutes=61)
    resolved = await unknown_outcome.resolve(
        session,
        letter_id,
        unknown_outcome.Outcome.SENT,
        author_id=None,
        now=resolved_at,
    )
    await session.commit()
    assert resolved.status is MessageStatus.SENT
    ended = await autosend.run(session, NullTransport(), mode, now=resolved_at)
    await session.commit()
    await watch.see(mode.id, title, ended.stall, resolved_at)

    assert ended == autosend.Passed(autosend.EMPTY)
    assert mode.unsure_id is None
    assert mode.stopped_at == resolved_at
    assert mode.stop_reason == autosend.EMPTY
    assert await autosend.running(session, Stage.DONORS) is None
    assert await _statuses(session) == [MessageStatus.SENT]
    assert len(notices) == 2
    assert notices[1].startswith(f"прошло: {title}")


@pytest.mark.usefixtures("filled_legal")
async def test_stuck_letter_without_saved_id_holds_the_empty_queue(
    session: AsyncSession,
) -> None:
    letter = await stuck_first(session, since=WEDNESDAY_NOON - timedelta(minutes=10))
    mode = await _started(session)
    assert mode.unsure_id is None

    passed = await autosend.run(session, NullTransport(), mode, now=WEDNESDAY_NOON)

    assert passed.stall == passed.state
    assert f"исход письма №{letter.id} неизвестен" in passed.state
    assert mode.stopped_at is None
    assert await _statuses(session) == [MessageStatus.SENDING]


@pytest.mark.usefixtures("filled_legal")
@pytest.mark.parametrize(
    ("stage", "audience"),
    [(Stage.DONORS, "links"), (Stage.ADVERTISERS, "niche")],
)
@pytest.mark.parametrize("saved", [False, True])
async def test_other_queue_does_not_hold_the_launch(
    session: AsyncSession, stage: Stage, audience: str, saved: bool
) -> None:
    offer = await _sending_offer(session, since=WEDNESDAY_NOON - timedelta(minutes=10))
    mode, fresh = await autosend.start(
        session,
        stage,
        audience,
        by=None,
        now=WEDNESDAY_NOON,
    )
    assert fresh
    if saved:
        mode.unsure_id = offer.id
    await session.commit()

    passed = await autosend.run(session, NullTransport(), mode, now=WEDNESDAY_NOON)

    assert passed == autosend.Passed(autosend.EMPTY)
    assert mode.stopped_at == WEDNESDAY_NOON
    assert mode.unsure_id is None
    assert await _statuses(session) == [MessageStatus.SENDING]


async def test_empty_queue_without_unknown_outcome_finishes_immediately(
    session: AsyncSession,
) -> None:
    mode, fresh = await autosend.start(
        session,
        Stage.DONORS,
        "links",
        by=None,
        now=WEDNESDAY_NOON,
    )
    assert fresh

    passed = await autosend.run(session, NullTransport(), mode, now=WEDNESDAY_NOON)

    assert passed == autosend.Passed(autosend.EMPTY)
    assert mode.stopped_at == WEDNESDAY_NOON
    assert mode.stop_reason == autosend.EMPTY
    assert await autosend.running(session, Stage.DONORS) is None
