"""Бессрочная отписка и жалоба сохраняются поверх прежних ограничений."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from backend.features.core.domain import MessageStatus, Stage, SuppressionReason
from backend.features.core.models.donor import ContactModel
from backend.features.core.models.ops import SuppressionModel
from backend.features.core.models.outreach import MessageModel
from backend.features.letters.building import BuildRequest, QueueBuilder
from backend.features.letters.events import DeliveryEvent, apply_events
from backend.features.letters.optout import unsubscribe_domain
from backend.features.letters.sending import Sending, SuppressedError
from backend.features.letters.transport import NullTransport, Outgoing
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from tests.conftest import make_donor, make_sender
from tests.test_letters_queue import FakeRewriter
from tests.thread_letters import first_letter

HOST = "pause.example.test"
EMAIL = f"editor@{HOST}"


class RecordingTransport(NullTransport):
    def __init__(self) -> None:
        self.seen: list[Outgoing] = []

    async def send(self, outgoing: Outgoing) -> str:
        self.seen.append(outgoing)
        return await super().send(outgoing)


async def _pause(session: AsyncSession, domain_id: int) -> SuppressionModel:
    pause = SuppressionModel(
        domain_id=domain_id,
        reason=SuppressionReason.MANUAL,
        created_by="временная пауза после размещения",
        expires_at=datetime.now(UTC) + timedelta(days=1),
    )
    session.add(pause)
    await session.flush()
    return pause


async def _expire(session: AsyncSession, pause: SuppressionModel) -> None:
    pause.expires_at = datetime.now(UTC) - timedelta(days=1)
    await session.flush()


async def _build(session: AsyncSession) -> None:
    await QueueBuilder(session, FakeRewriter()).build(  # type: ignore[arg-type]
        BuildRequest(campaign_name="Проверка бессрочного запрета")
    )
    await session.flush()


async def _assert_held(session: AsyncSession, domain_id: int) -> None:
    for stage in (Stage.DONORS, Stage.ADVERTISERS):
        rows = await session.scalars(
            select(SuppressionModel).where(
                SuppressionModel.domain_id == domain_id,
                SuppressionModel.holds(stage, datetime.now(UTC)),
            )
        )
        held = rows.one()
        assert held.stage is None
        assert held.expires_at is None


async def test_unsubscribe_outlives_pause_at_build(
    session: AsyncSession, filled_legal: None
) -> None:
    domain = await make_donor(session, HOST, email=EMAIL)
    other = await make_donor(session, "free.example.test", email="editor@free.example.test")
    pause = await _pause(session, domain.id)
    control = await _pause(session, other.id)
    until = pause.expires_at

    first = await unsubscribe_domain(session, domain.id, source="кнопка")
    again = await unsubscribe_domain(session, domain.id, source="повтор")
    await session.flush()
    await session.refresh(pause)
    assert pause.expires_at == until
    assert pause.reason is SuppressionReason.MANUAL
    await _expire(session, pause)
    await _expire(session, control)

    await _build(session)
    built = await session.scalars(select(MessageModel.domain_id))
    assert built.all() == [other.id]
    assert first is not None
    assert first.first_time
    assert again is not None
    assert not again.first_time
    await _assert_held(session, domain.id)
    rows = await session.scalars(
        select(SuppressionModel).where(SuppressionModel.domain_id == domain.id)
    )
    records = rows.all()
    assert len(records) == 2
    permanent = [row for row in records if row.expires_at is None]
    assert [(row.reason, row.created_by) for row in permanent] == [
        (SuppressionReason.UNSUBSCRIBED, "кнопка")
    ]


async def test_requeued_letter_is_refused_after_pause(
    session: AsyncSession, filled_legal: None
) -> None:
    domain = await make_donor(session, HOST, email=EMAIL)
    await make_sender(session, "outreach@mail.example.test")
    await _build(session)
    letter = (await session.scalars(select(MessageModel))).one()
    pause = await _pause(session, domain.id)
    await unsubscribe_domain(session, domain.id, source="кнопка")
    await session.flush()
    await session.refresh(letter)
    assert letter.status is MessageStatus.STOPPED
    await _expire(session, pause)
    letter.status = MessageStatus.QUEUED
    await session.flush()
    transport = RecordingTransport()

    with pytest.raises(SuppressedError):
        await Sending(session, transport, now=datetime.now(UTC)).send(letter.id)
    assert transport.seen == []


async def test_donor_complaint_over_sales_only_ban(session: AsyncSession) -> None:
    letter = await first_letter(session, host=HOST)
    contact = await session.get(ContactModel, letter.contact_id)
    assert contact is not None
    now = datetime.now(UTC)
    letter.status = MessageStatus.SENT
    letter.sent_at = now
    letter.next_action_at = now + timedelta(days=3)
    sales = SuppressionModel(
        domain_id=letter.domain_id,
        stage=Stage.SALES,
        reason=SuppressionReason.MANUAL,
        created_by="только продажи",
    )
    session.add(sales)
    await session.flush()
    event = DeliveryEvent("spamreport", letter.id, contact.email)

    report = await apply_events(session, [event], now=now)
    await session.flush()
    assert report.complained == 1
    assert letter.next_action_at is None
    await _assert_held(session, letter.domain_id)
    await apply_events(session, [event], now=now)
    await session.flush()
    await session.refresh(sales)
    assert sales.stage is Stage.SALES
    assert sales.reason is SuppressionReason.MANUAL
    assert sales.expires_at is None
    rows = await session.scalars(
        select(SuppressionModel).where(SuppressionModel.domain_id == letter.domain_id)
    )
    records = rows.all()
    assert len(records) == 2
    assert [row.reason for row in records if row.stage is None] == [SuppressionReason.COMPLAINED]
    await _assert_held(session, letter.domain_id)
