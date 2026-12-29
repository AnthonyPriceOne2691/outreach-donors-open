"""№2462. Готовое письмо за первой страницей очереди автоотправки."""

from __future__ import annotations

import pytest
from backend.config import outreach as outreach_cfg
from backend.features.core.domain import MessageStatus, Stage
from backend.features.core.models.domain import DomainModel
from backend.features.core.models.donor import DonorModel
from backend.features.core.models.outreach import CampaignModel, MessageModel
from backend.features.letters import autosend, batch
from backend.features.letters.transport import NullTransport
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from tests.test_letters_autosend import WEDNESDAY_NOON, _office_hours, _started, _statuses
from tests.test_letters_send_queue import _queue


async def _first_page(session: AsyncSession) -> None:
    """Двести первых писем без страны получателя используют запасной пояс."""
    campaign = CampaignModel(name="Первая страница", stage=Stage.DONORS, status="draft")
    domains = [DomainModel(host=f"page-{n}.example.test") for n in range(200)]
    session.add_all([campaign, *domains])
    await session.flush()
    session.add_all(
        [
            MessageModel(
                campaign_id=campaign.id,
                domain_id=domain.id,
                step=0,
                status=MessageStatus.QUEUED,
                subject="Question",
                body="Good afternoon!",
                uniqueness_pct=0.2,
                idempotency_key=f"autosend-page:{domain.host}:0",
            )
            for domain in domains
        ]
    )
    await session.flush()


@pytest.mark.usefixtures("filled_legal")
@pytest.mark.parametrize("obstacle", ["templates", "closed", "all_templates"])
async def test_autosend_reads_past_the_first_page(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, obstacle: str
) -> None:
    """В полдень UTC в Нью-Йорке ещё рано, в Берлине рабочий день."""
    _office_hours(monkeypatch)
    zone = "America/New_York" if obstacle == "closed" else "Europe/Berlin"
    monkeypatch.setattr(outreach_cfg, "AUTOSEND_ZONE", zone)
    await _first_page(session)
    await _queue(session, 1)
    letters = (await session.scalars(select(MessageModel).order_by(MessageModel.id))).all()
    assert len(letters) == 201
    assert len({letter.domain_id for letter in letters}) == 201
    assert len({letter.idempotency_key for letter in letters}) == 201
    last = letters[-1]
    assert last.contact_id is not None
    await session.execute(
        update(DonorModel).where(DonorModel.domain_id == last.domain_id).values(geo="de")
    )
    await session.execute(update(MessageModel).values(uniqueness_pct=0.2))
    if obstacle != "closed":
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


@pytest.mark.usefixtures("filled_legal")
async def test_nearest_opening_is_on_the_second_page(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """В 06:00 UTC оба окна закрыты, берлинское откроется раньше нью-йоркского."""
    _office_hours(monkeypatch)
    monkeypatch.setattr(outreach_cfg, "AUTOSEND_ZONE", "America/New_York")
    await _first_page(session)
    await _queue(session, 1)
    letters = (await session.scalars(select(MessageModel).order_by(MessageModel.id))).all()
    assert len(letters) == 201
    last = letters[-1]
    assert last.contact_id is not None
    await session.execute(
        update(DonorModel).where(DonorModel.domain_id == last.domain_id).values(geo="de")
    )
    await session.execute(update(MessageModel).values(uniqueness_pct=0.2))
    await session.commit()
    mode = await _started(session)
    now = WEDNESDAY_NOON.replace(hour=6)

    passed = await autosend.run(session, NullTransport(), mode, now=now)

    assert passed.state == (
        "ждёт рабочего времени получателей — ближайшее откроется в 09:00 по их времени "
        "(ср 04.11, Europe/Berlin)"
    )
    assert passed.stall is None
    assert mode.stopped_at is None
    assert mode.state == passed.state
    assert await _statuses(session) == [MessageStatus.QUEUED] * 201
