"""Первое письмо продаж учитывает историю адреса в других направлениях."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from backend.features.core.domain import ContactSource, MessageStatus, Stage
from backend.features.core.models.domain import DomainModel
from backend.features.core.models.donor import ContactModel
from backend.features.core.models.outreach import CampaignModel, MessageModel
from backend.features.letters.sending import NotReadyError, Sending
from backend.features.sales import accept_all, autosend_window, queue, queue_plan
from backend.features.sales.models import SalesLeadModel
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession
from tests import test_sales_send_world as w
from tests.test_sales_send import _lead_of, _seen, _transports
from tests.test_sales_send_not_writing import JANE, _built

WORDS = "за последние 180 дней был отказ доставки на этот адрес — первое письмо не уходит"
HARD = "550 5.1.1 user unknown"


async def _history(
    session: AsyncSession,
    lead: SalesLeadModel,
    at: datetime,
    *,
    stage: Stage = Stage.DONORS,
    failure: str = HARD,
    delivered: datetime | None = None,
) -> None:
    # Доставка другого направления не должна занимать сайт самого лида.
    history_domain = DomainModel(host=f"history-{lead.id}.example.test")
    session.add(history_domain)
    await session.flush()
    assert history_domain.id != lead.domain_id
    campaign = CampaignModel(stage=stage, name="История доставки")
    contact = ContactModel(
        domain_id=history_domain.id,
        email=lead.email.upper(),
        source=next(iter(ContactSource)),
    )
    session.add_all([campaign, contact])
    await session.flush()
    session.add(
        MessageModel(
            campaign_id=campaign.id,
            domain_id=history_domain.id,
            contact_id=contact.id,
            status=MessageStatus.BOUNCED,
            sent_at=at,
            failure_reason=failure,
            idempotency_key=f"bounce-{contact.id}",
        )
    )
    if delivered is not None:
        session.add(
            MessageModel(
                campaign_id=campaign.id,
                domain_id=history_domain.id,
                contact_id=contact.id,
                status=MessageStatus.DELIVERED,
                sent_at=at - timedelta(days=1),
                delivered_at=delivered,
                idempotency_key=f"delivery-{contact.id}",
            )
        )
    await session.flush()


@pytest.mark.parametrize("stage", [Stage.DONORS, Stage.ADVERTISERS])
async def test_other_stage_blocks_build_and_forecast(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, stage: Stage
) -> None:
    setup = await w.world(session, monkeypatch)
    own = setup.hypothesis_id
    now = datetime.now(UTC)
    for email in (JANE, "olga@beta.example.test"):
        lead = await w.lead(session, own, email, verification_status="hunter:valid")
        await _history(session, lead, now - timedelta(days=2), stage=stage)
    forecast = await queue_plan.decisions(session, hypothesis_id=own, now=now)
    assert forecast.writes == {}
    assert forecast.waits[own] == {WORDS: 2}
    model = w.CorridorRewriter()
    reads: list[str] = []

    def count(_conn: object, _cursor: object, statement: str, *_args: object) -> None:
        if "delivery_address" in statement:
            reads.append(statement)

    connection = (await session.connection()).sync_connection
    event.listen(connection, "before_cursor_execute", count)
    try:
        report = await queue.build(session, model, hypothesis_id=own, limit=2)
    finally:
        event.remove(connection, "before_cursor_execute", count)
    assert report.prepared == 0
    assert report.waiting == {WORDS: 2}
    assert model.seen == []
    assert len(reads) == 1


@pytest.mark.parametrize(
    ("age", "failure", "delivery_offset", "expected"),
    [
        (180, HARD, None, WORDS),
        (181, HARD, None, None),
        (3, "451 4.7.1 temporary failure", None, None),
        (3, "552 5.2.2 mailbox full", None, None),
        (3, HARD, 1, None),
        (3, HARD, 0, WORDS),
        (3, HARD, -1, WORDS),
    ],
)
async def test_history_window_and_later_delivery(
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    age: int,
    failure: str,
    delivery_offset: int | None,
    expected: str | None,
) -> None:
    setup = await w.world(session, monkeypatch)
    lead = await w.lead(session, setup.hypothesis_id, JANE, verification_status="hunter:valid")
    at = w.NOW - timedelta(days=age)
    delivered = None if delivery_offset is None else at + timedelta(days=delivery_offset)
    await _history(session, lead, at, failure=failure, delivered=delivered)
    result = await queue_plan.decisions(session, hypothesis_id=setup.hypothesis_id, now=w.NOW)
    if expected is None:
        assert result.writes == {setup.hypothesis_id: 1}
        assert result.waits == {}
    else:
        assert result.writes == {}
        assert result.waits[setup.hypothesis_id] == {expected: 1}


async def test_bounce_after_build_stops_transport(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup = await w.world(session, monkeypatch)
    [letter] = await _built(session, setup, JANE)
    lead = await _lead_of(session, letter)
    now = datetime.now(UTC)
    await _history(session, lead, now - timedelta(days=1))
    waiting = await autosend_window.in_window(session, now)
    assert waiting.ids == ()
    assert waiting.held == 1
    assert waiting.queued == 0
    assert autosend_window.held(waiting) == f"{WORDS} (1)"
    assert await autosend_window.queue_stuck(session) == {WORDS: 1}
    source = _transports()
    with pytest.raises(NotReadyError, match="180 дней был отказ доставки"):
        await Sending(session, source, now=w.NOW).send(letter.id)
    assert _seen(source) == []
    await session.refresh(letter)
    assert letter.status is MessageStatus.QUEUED


async def test_empty_batch_has_no_holds(session: AsyncSession) -> None:
    assert await accept_all.closed_for(session, []) is accept_all.NOTHING
