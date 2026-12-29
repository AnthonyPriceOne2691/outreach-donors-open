"""Последняя сверка продаж перед первым письмом и добивкой.

Письмо собирает штатная очередь. Запрет возникает после сборки либо после первой
отправки. Для проверяемого шага берём отдельный подставной транспорт без вызовов.
Все адреса синтетические.
"""

from __future__ import annotations

import pytest
from backend.features.core.domain import MessageStatus, Stage, SuppressionReason
from backend.features.core.models.ops import SuppressionModel
from backend.features.core.models.outreach import MessageModel
from backend.features.letters import followups
from backend.features.letters.sending import Sending
from backend.features.sales import hypotheses, queue
from backend.features.sales.mail import LeadStoppedError
from backend.features.sales.models import LeadStatus, SalesLeadModel
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from tests import test_sales_send_world as w
from tests.test_sales_send import FIRST_DUE, _seen, _transports

ADDRESS = "jane@acme.example.test"
OTHER = "ivan@acme.example.test"
CHANGED = "anna@acme.example.test"


@pytest.fixture
async def world(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> w.World:
    return await w.world(session, monkeypatch)


async def _prepared(
    session: AsyncSession, world: w.World, *, followup: bool
) -> tuple[SalesLeadModel, MessageModel]:
    lead = await w.lead(session, world.hypothesis_id, ADDRESS, verification_status="hunter:valid")
    built = await queue.build(
        session, w.CorridorRewriter(), hypothesis_id=world.hypothesis_id, limit=1
    )
    assert built.prepared == 1
    first = (await session.scalars(select(MessageModel))).one()
    assert first.status is MessageStatus.QUEUED
    assert lead.status is LeadStatus.READY
    assert lead.verification_status == "hunter:valid"
    if followup:
        initial = _transports()
        await Sending(session, initial, now=w.NOW).send(first.id)
        assert [out.to for out in _seen(initial)] == [ADDRESS]
        await session.refresh(first)
        assert first.status is MessageStatus.SENT
        assert first.next_action_at is not None
        assert first.next_action_at <= FIRST_DUE
    return lead, first


async def _refused(
    session: AsyncSession, first: MessageModel, *, followup: bool, reason: str
) -> None:
    await session.flush()
    source = _transports()
    if followup:
        report = await followups.send_due(session, transport=source, limit=1, now=FIRST_DUE)
        assert _seen(source) == []
        assert (report.sent, report.stopped, report.postponed) == (0, 1, 0)
        await session.refresh(first)
        assert first.next_action_at is None
        second = await session.scalar(
            select(MessageModel).where(
                MessageModel.thread_id == first.thread_id, MessageModel.step == first.step + 1
            )
        )
        assert second is not None
        assert second.status is MessageStatus.STOPPED
    else:
        with pytest.raises(LeadStoppedError, match=reason):
            await Sending(session, source, now=w.NOW).send(first.id)
        assert _seen(source) == []
        await session.refresh(first)
        assert first.status is MessageStatus.QUEUED


@pytest.mark.parametrize("followup", [False, True], ids=["first", "followup"])
async def test_closed_lead_is_reread_before_transport(
    session: AsyncSession, world: w.World, followup: bool
) -> None:
    """В базе лид уже закрыт человеком, в сессии отправки сохранился прежний объект."""
    lead, first = await _prepared(session, world, followup=followup)
    await session.execute(
        update(SalesLeadModel)
        .where(SalesLeadModel.id == lead.id)
        .values(status=LeadStatus.REJECTED)
        .execution_options(synchronize_session=False)
    )
    assert lead.status is LeadStatus.READY
    status = await session.scalar(select(SalesLeadModel.status).where(SalesLeadModel.id == lead.id))
    assert status is LeadStatus.REJECTED

    await _refused(session, first, followup=followup, reason="сняли")


@pytest.mark.parametrize("followup", [False, True], ids=["first", "followup"])
async def test_previous_verdict_does_not_authorize_another_address(
    session: AsyncSession, world: w.World, followup: bool
) -> None:
    """Время правки прежнее, поэтому одна сверка updated_at подмену адреса не обнаружит."""
    lead, first = await _prepared(session, world, followup=followup)
    assert ADDRESS in first.idempotency_key
    await session.execute(
        update(SalesLeadModel)
        .where(SalesLeadModel.id == lead.id)
        .values(email=CHANGED, updated_at=SalesLeadModel.updated_at)
    )
    await session.refresh(lead)
    assert (lead.email, lead.verification_status) == (CHANGED, "hunter:valid")
    assert lead.status is LeadStatus.READY

    await _refused(session, first, followup=followup, reason="адрес лида изменился")


@pytest.mark.parametrize("followup", [False, True], ids=["first", "followup"])
@pytest.mark.parametrize("target", ["email", "domain"])
@pytest.mark.parametrize("reason", [SuppressionReason.UNSUBSCRIBED, SuppressionReason.COMPLAINED])
async def test_donor_request_stops_sales_before_transport(
    session: AsyncSession, world: w.World, followup: bool, target: str, reason: SuppressionReason
) -> None:
    """Запись доноров появляется без предварительного снятия писем из очереди продаж."""
    lead, first = await _prepared(session, world, followup=followup)
    session.add(
        SuppressionModel(
            stage=Stage.DONORS,
            reason=reason,
            email=ADDRESS.upper() if target == "email" else None,
            domain_id=lead.domain_id if target == "domain" else None,
        )
    )

    await _refused(session, first, followup=followup, reason=reason.value)


@pytest.mark.parametrize("followup", [False, True], ids=["first", "followup"])
async def test_another_hypothesis_takes_the_company_before_transport(
    session: AsyncSession, world: w.World, followup: bool
) -> None:
    other = await hypotheses.add(session, "Другая гипотеза", None)
    earlier = await w.lead(session, other.id, OTHER, verification_status="hunter:valid")
    earlier.status = LeadStatus.NEW
    await session.flush()
    lead, first = await _prepared(session, world, followup=followup)
    assert earlier.id < lead.id
    assert earlier.domain_id == lead.domain_id
    assert earlier.hypothesis_id != lead.hypothesis_id
    earlier.status = LeadStatus.READY

    await _refused(session, first, followup=followup, reason="компания уже в работе гипотезы")


async def test_same_hypothesis_keeps_both_steps_available(
    session: AsyncSession, world: w.World
) -> None:
    """Ранний готовый коллега той же гипотезы не запрещает письмо и добивку."""
    earlier = await w.lead(session, world.hypothesis_id, OTHER, verification_status="hunter:valid")
    earlier.status = LeadStatus.NEW
    await session.flush()
    lead, first = await _prepared(session, world, followup=False)
    assert earlier.id < lead.id
    assert earlier.domain_id == lead.domain_id
    earlier.status = LeadStatus.READY
    await session.flush()
    source = _transports()

    await Sending(session, source, now=w.NOW).send(first.id)
    report = await followups.send_due(session, transport=source, limit=1, now=FIRST_DUE)

    assert (report.sent, report.stopped, report.postponed) == (1, 0, 0)
    assert [out.to for out in _seen(source)] == [ADDRESS, ADDRESS]
