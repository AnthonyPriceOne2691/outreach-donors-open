"""№2462. Готовое письмо за первой страницей очереди автоотправки."""

from __future__ import annotations

import pytest
from backend.features.core.domain import MessageStatus
from backend.features.core.models.donor import DonorModel
from backend.features.core.models.outreach import MessageModel
from backend.features.letters import autosend, batch
from backend.features.letters.transport import NullTransport
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from tests.test_letters_autosend import WEDNESDAY_NOON, _office_hours, _started, _statuses
from tests.test_letters_send_queue import _queue


@pytest.mark.usefixtures("filled_legal")
@pytest.mark.parametrize("obstacle", ["templates", "closed", "all_templates"])
async def test_autosend_reads_past_the_first_page(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, obstacle: str
) -> None:
    """В полдень UTC в Нью-Йорке ещё рано, в Берлине рабочий день."""
    _office_hours(monkeypatch)
    await _queue(session, 201)
    letters = (await session.scalars(select(MessageModel).order_by(MessageModel.id))).all()
    assert len(letters) == 201
    last = letters[-1]
    await session.execute(update(DonorModel).values(geo="de"))
    await session.execute(update(MessageModel).values(uniqueness_pct=0.2))
    if obstacle == "closed":
        await session.execute(
            update(DonorModel).where(DonorModel.domain_id != last.domain_id).values(geo="us")
        )
    else:
        templates = letters if obstacle == "all_templates" else letters[:-1]
        await session.execute(
            update(MessageModel)
            .where(MessageModel.id.in_([letter.id for letter in templates]))
            .values(uniqueness_pct=0.0)
        )
    await session.commit()
    mode = await _started(session)

    passed = await autosend.run(session, NullTransport(), mode, now=WEDNESDAY_NOON)

    statuses = await _statuses(session)
    assert mode.stopped_at is None
    if obstacle == "all_templates":
        assert statuses == [MessageStatus.QUEUED] * 201
        assert passed.state == f"ушло 0, {batch.TEMPLATED} — 201"
        assert passed.stall == passed.state
        return
    assert statuses == [MessageStatus.QUEUED] * 200 + [MessageStatus.SENT]
    assert passed.stall is None
    if obstacle == "templates":
        assert passed.state == f"ушло 1, {batch.TEMPLATED} — 200"
    else:
        assert passed.state == "ушло 1"
