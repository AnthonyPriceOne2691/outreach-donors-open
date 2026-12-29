"""Разгон и дневной лимит ящика меняются в полночь UTC."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from backend.features.core.domain import MessageStatus, Stage
from backend.features.core.models.outreach import MessageModel, SenderModel
from backend.features.letters.sending import Sending
from backend.features.letters.transport import NullTransport, Outgoing
from backend.features.outreach import senders
from backend.features.outreach.repository import OutreachRepository
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from tests.test_sending_limits import _queue

MOSCOW = ZoneInfo("Europe/Moscow")
BEFORE = datetime(2026, 12, 16, 23, 59, 59, tzinfo=UTC)
AFTER = datetime(2026, 12, 17, 0, 0, 2, tzinfo=UTC)


def test_warmup_changes_at_utc_midnight_in_moscow() -> None:
    box = SenderModel(
        daily_cap=20,
        warmup_started_at=datetime(2026, 12, 15, tzinfo=UTC),
        warmup_first_sent_at=datetime(2026, 12, 16, 12, tzinfo=UTC),
    )
    asked = datetime(2026, 12, 18, 1, tzinfo=MOSCOW)
    midnight = asked.replace(hour=3)

    current = senders.warmup_state(box, now=asked)
    last = senders.warmup_state(box, now=midnight - timedelta(seconds=1))
    following = senders.warmup_state(box, now=midnight)

    assert (current.day, current.allowance) == (2, 5)
    assert current == senders.warmup_state(box, now=asked.astimezone(UTC))
    assert last == current
    assert (following.day, following.allowance) == (3, 10)


@pytest.mark.parametrize("projected", [False, True])
def test_first_letter_uses_its_utc_date(projected: bool) -> None:
    first = BEFORE.astimezone(MOSCOW)
    box = SenderModel(
        daily_cap=20,
        warmup_started_at=BEFORE - timedelta(days=1),
        warmup_first_sent_at=None if projected else first,
    )
    state = senders.warmup_state(
        box,
        now=datetime(2026, 12, 18, tzinfo=UTC),
        assumed=first if projected else None,
    )

    assert (state.day, state.allowance) == (3, 10)


class _AcrossMidnight(NullTransport):
    """Тестовые часы переходят через полночь во время передачи письма."""

    now = BEFORE

    async def send(self, outgoing: Outgoing) -> str:
        assert self.now == BEFORE
        receipt = await super().send(outgoing)
        self.now = AFTER
        return receipt


@pytest.mark.usefixtures("filled_legal")
async def test_midnight_reply_keeps_the_letter_in_the_previous_day(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _queue(session, 1, ["box@mail.example.test"], cap=1)
    box = await session.scalar(select(SenderModel))
    letter = await session.scalar(select(MessageModel))
    assert box is not None
    assert letter is not None
    senders.enable(box, now=BEFORE - timedelta(hours=1))
    await session.commit()
    transport = _AcrossMidnight()
    sending = Sending(session, transport)
    monkeypatch.setattr(sending, "_moment", lambda: transport.now)

    outcome = await sending.send(letter.id)
    await session.refresh(letter)
    await session.refresh(box)

    assert transport.now == AFTER
    assert not outcome.real
    assert letter.status is MessageStatus.SENT
    assert letter.sender_id == box.id
    assert letter.sent_at == BEFORE
    assert box.warmup_first_sent_at == BEFORE
    assert senders.warmup_state(box, now=AFTER).day == 2
    repository = OutreachRepository(session)
    yesterday = await repository.sent_today(now=BEFORE, first_only=True)
    today = await repository.sent_today(now=AFTER, first_only=True)
    assert yesterday == {box.id: 1}
    assert today == {}
    assert senders.pick([box], sent_today=yesterday, stage=Stage.DONORS, now=BEFORE) is None
    ready = senders.pick([box], sent_today=today, stage=Stage.DONORS, now=AFTER)
    assert ready is not None
    assert ready.remaining == 1
