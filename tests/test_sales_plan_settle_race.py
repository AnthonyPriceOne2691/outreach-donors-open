"""Постановка первого письма во время проверки завершения гипотезы плана."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from backend.config import sales as sales_cfg
from backend.features.core.domain import MessageStatus, Stage
from backend.features.core.models.domain import DomainModel
from backend.features.core.models.outreach import CampaignModel, MessageModel, ThreadModel
from backend.features.letters.chain import FIRST_STEP
from backend.features.sales import queue_plan
from backend.features.sales.models import (
    LeadSource,
    LeadStatus,
    SalesChainTemplateModel,
    SalesLeadModel,
    SalesThreadModel,
)
from backend.features.sales.plan_models import PlanStage, PlanStatus
from sqlalchemy.ext.asyncio import AsyncSession
from tests.test_sales_autobuild import _AutoJobs
from tests.test_sales_plan_tick import conveyor, step
from tests.test_sales_plan_waves import NOW, make_plan, sheet
from tests.test_sales_segment_estimate import _settings
from tests.test_send_race import committed_sessions

__all__ = ["_settings", "conveyor"]


async def _ready(session: AsyncSession, hypothesis_id: int) -> SalesLeadModel:
    domain = DomainModel(host="settle-race.example")
    session.add(domain)
    await session.flush()
    lead = SalesLeadModel(
        hypothesis_id=hypothesis_id,
        domain_id=domain.id,
        email="alex@settle-race.example",
        language="en",
        source=LeadSource.IMPORT,
        status=LeadStatus.READY,
        verification_status="hunter:valid",
        verified_at=NOW,
    )
    session.add(lead)
    for number in (1, 2, 3):
        session.add(
            SalesChainTemplateModel(
                hypothesis_id=hypothesis_id,
                step=number,
                language="en",
                subject="Example" if number == 1 else None,
                body="[text] fixed\nExample message",
                active=True,
            )
        )
    await session.flush()
    return lead


async def _enqueue(session: AsyncSession, lead_id: int, domain_id: int) -> int:
    campaign = CampaignModel(stage=Stage.SALES, name="Проверка очереди")
    session.add(campaign)
    await session.flush()
    thread = ThreadModel(domain_id=domain_id, campaign_id=campaign.id)
    session.add(thread)
    await session.flush()
    session.add(
        SalesThreadModel(
            thread_id=thread.id,
            lead_id=lead_id,
            language="en",
            chain_version="chain-test",
        )
    )
    message = MessageModel(
        campaign_id=campaign.id,
        thread_id=thread.id,
        domain_id=domain_id,
        step=FIRST_STEP,
        status=MessageStatus.QUEUED,
        idempotency_key=f"settle-race-{lead_id}",
    )
    session.add(message)
    await session.flush()
    message_id = message.id
    await session.commit()
    return message_id


async def test_enqueue_between_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    """Вторая сессия фиксирует письмо после чтения очереди и до выборки кандидатов."""
    monkeypatch.setattr(sales_cfg, "AUTOBUILD", False)
    async with committed_sessions() as factory, factory() as session:
        plan = await make_plan(session)
        row = await sheet(session, plan, keys=())
        row.stage = PlanStage.SENDING.value
        lead = await _ready(session, row.hypothesis_id)
        lead_id, domain_id = lead.id, lead.domain_id
        await session.commit()
        await session.refresh(row)
        original = queue_plan.decisions
        before = await original(session, now=NOW, hypothesis_id=row.hypothesis_id)
        assert before.writes == {row.hypothesis_id: 1}
        enqueued: list[int] = []

        async def between(
            reader: AsyncSession, *, now: datetime, hypothesis_id: int
        ) -> queue_plan.Decisions:
            assert reader is session
            assert hypothesis_id == row.hypothesis_id
            async with factory() as writer:
                enqueued.append(await _enqueue(writer, lead_id, domain_id))
            found = await original(reader, now=now, hypothesis_id=hypothesis_id)
            assert found.unwritten(hypothesis_id) == 0
            return found

        jobs = _AutoJobs()
        with monkeypatch.context() as patch:
            patch.setattr(queue_plan, "decisions", between)
            await step(session, jobs, now=NOW)

        [message_id] = enqueued
        await session.refresh(row)
        await session.refresh(plan)
        assert (row.stage, plan.status) == (PlanStage.SENDING, PlanStatus.RUNNING)
        message = await session.get_one(MessageModel, message_id)
        assert message.status is MessageStatus.QUEUED

        # Меняем только состояние синтетической записи, без обращения к почте.
        message.status = MessageStatus.SENT
        message.sent_at = NOW + timedelta(minutes=1)
        await session.commit()
        await step(session, jobs, now=NOW + timedelta(minutes=2))
        await session.refresh(row)
        await session.refresh(plan)
        assert (row.stage, plan.status) == (PlanStage.DONE, PlanStatus.DONE)


async def test_empty_plan_finishes(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sales_cfg, "AUTOBUILD", False)
    plan = await make_plan(session)
    row = await sheet(session, plan, keys=())
    row.stage = PlanStage.SENDING.value
    await session.flush()

    await step(session, _AutoJobs(), now=NOW)

    await session.refresh(row)
    await session.refresh(plan)
    assert (row.stage, plan.status) == (PlanStage.DONE, PlanStatus.DONE)
