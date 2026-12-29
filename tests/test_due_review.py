"""Разбор добивок на синтетических переписках без переноса сроков."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from backend.config import outreach as cfg
from backend.features.core.domain import (
    MessageStatus,
    ReplyKind,
    SenderStatus,
    Stage,
    SuppressionReason,
)
from backend.features.core.models.advertisers import AdvertiserModel
from backend.features.core.models.donor import ContactModel, DonorModel
from backend.features.core.models.ops import SuppressionModel
from backend.features.core.models.outreach import (
    CampaignModel,
    MessageModel,
    ReplyModel,
    SenderModel,
    SendingDomainModel,
    ThreadModel,
)
from backend.features.letters.chain import MAX_STEPS
from backend.features.letters.due_review import DueReview, Reason, due_review
from backend.features.replies.repository import ReplyRepository
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from tests.test_followups import NOW, _chain_start
from tests.test_letters_advertisers import donor_of_the_link, sent_offer
from tests.test_site_role_at_send import _live

LATER = NOW + timedelta(days=2)


async def _snapshot(session: AsyncSession) -> list[object]:
    tables = (
        MessageModel,
        ThreadModel,
        ReplyModel,
        CampaignModel,
        SenderModel,
        SendingDomainModel,
        ContactModel,
        SuppressionModel,
        DonorModel,
        AdvertiserModel,
    )
    result: list[object] = []
    for model in tables:
        table = model.__table__
        rows = await session.execute(select(table).order_by(*table.primary_key.columns))
        result.append(rows.all())
    return result


async def _review(session: AsyncSession, at: datetime = LATER) -> DueReview:
    await session.flush()
    before = await _snapshot(session)
    report = await due_review(session, now=at)
    assert not session.dirty
    assert not session.new
    assert not session.deleted
    assert await _snapshot(session) == before
    assert report.total == len({row.previous_id for row in report.rows})
    assert all(row.next_step.strip() for row in report.rows)
    assert all(row.thread_id not in report.answered for row in report.rows)
    return report


async def test_due_dates_and_order(session: AsyncSession, filled_legal: None) -> None:
    at = NOW + timedelta(days=15)
    first, _ = await _chain_start(session, host="a.example.test", followup_days=[15])
    second, _ = await _chain_start(session, host="b.example.test", followup_days=[14])
    oldest, _ = await _chain_start(session, host="c.example.test", followup_days=[2])
    await _chain_start(session, host="future.example.test", followup_days=[16])
    report = await _review(session, at)
    assert [row.previous_id for row in report.rows] == [oldest.id, second.id, first.id]
    assert [row.overdue_days for row in report.rows] == [13, 1, 0]
    assert [row.sender_id for row in report.rows] == [
        oldest.sender_id,
        second.sender_id,
        first.sender_id,
    ]
    assert all(row.step == 1 for row in report.rows)
    assert all(row.reason is Reason.READY for row in report.rows)
    assert report.answered == ()


async def test_utc_midnight_and_future_minute(session: AsyncSession, filled_legal: None) -> None:
    first, _ = await _chain_start(session, followup_days=[1])
    midnight = LATER.replace(hour=0)
    first.next_action_at = midnight - timedelta(minutes=1)
    at = midnight.astimezone(timezone(timedelta(hours=-5)))
    [row] = (await _review(session, at)).rows
    assert row.overdue_days == 1
    assert row.due_at == midnight - timedelta(minutes=1)
    assert row.reason is Reason.WINDOW
    first.next_action_at = midnight + timedelta(minutes=1)
    assert (await _review(session, at)).rows == ()


@pytest.mark.parametrize(
    "reason",
    [Reason.NO_BOX, Reason.DISABLED, Reason.PAUSED, Reason.DOMAIN_PAUSED, Reason.REST],
)
async def test_original_box_only(
    session: AsyncSession, filled_legal: None, monkeypatch: pytest.MonkeyPatch, reason: Reason
) -> None:
    first, _ = await _chain_start(session, followup_days=[1])
    sender = await session.scalar(select(SenderModel).where(SenderModel.id == first.sender_id))
    assert sender is not None
    if reason is Reason.NO_BOX:
        first.sender_id = None
    elif reason is Reason.DISABLED:
        sender.enabled = False
    elif reason is Reason.PAUSED:
        sender.status = SenderStatus.PAUSED
    elif reason is Reason.DOMAIN_PAUSED:
        session.add(
            SendingDomainModel(
                domain=sender.domain, stage=Stage.DONORS, daily_limit=10, paused_at=NOW
            )
        )
    else:
        monkeypatch.setattr(cfg, "FOLLOWUP_GAP_MIN", 15)
        fresh, _ = await _chain_start(session, host="fresh.example.test", followup_days=[7])
        fresh.sender_id = first.sender_id
        fresh.sent_at = LATER - timedelta(minutes=1)
    [row] = (await _review(session)).rows
    assert row.reason is reason
    assert row.sender_id == first.sender_id
    assert row.due_at == NOW + timedelta(days=1)


@pytest.mark.parametrize("reason", [Reason.DAY, Reason.HOUR])
async def test_followup_limits(
    session: AsyncSession, filled_legal: None, monkeypatch: pytest.MonkeyPatch, reason: Reason
) -> None:
    first, _ = await _chain_start(session, followup_days=[1])
    prior, _ = await _chain_start(session, host="prior.example.test", followup_days=[1])
    prior.step = 1
    prior.sender_id = first.sender_id
    prior.sent_at = LATER - timedelta(minutes=45)
    prior.next_action_at = None
    monkeypatch.setattr(cfg, "FOLLOWUP_GAP_MIN", 15)
    monkeypatch.setattr(cfg, "FOLLOWUP_PER_SENDER_PER_DAY", 1 if reason is Reason.DAY else 5)
    monkeypatch.setattr(cfg, "FOLLOWUP_PER_SENDER_PER_HOUR", 1)
    [row] = (await _review(session)).rows
    assert row.previous_id == first.id
    assert row.reason is reason


@pytest.mark.parametrize("review", ["rejected", None])
async def test_changed_donor_decision(
    session: AsyncSession, filled_legal: None, review: str | None
) -> None:
    first, _ = await _chain_start(session, followup_days=[1])
    donor = await session.scalar(select(DonorModel).where(DonorModel.domain_id == first.domain_id))
    assert donor is not None
    donor.review = review
    [row] = (await _review(session)).rows
    assert row.reason is (Reason.REJECTED if review else Reason.DECISION)


async def test_closed_address(session: AsyncSession, filled_legal: None) -> None:
    first, _ = await _chain_start(session, followup_days=[1])
    session.add(
        SuppressionModel(
            domain_id=first.domain_id, reason=SuppressionReason.UNSUBSCRIBED, stage=Stage.DONORS
        )
    )
    [row] = (await _review(session)).rows
    assert row.reason is Reason.CLOSED


@pytest.mark.parametrize("clear", [True, False])
async def test_human_answer_counted_once_even_without_due_date(
    session: AsyncSession, filled_legal: None, clear: bool
) -> None:
    first, _ = await _chain_start(session, followup_days=[1])
    assert first.thread_id is not None
    for body in ("Hello", "More information"):
        session.add(ReplyModel(thread_id=first.thread_id, kind=ReplyKind.HUMAN, raw_body=body))
    if clear:
        assert await ReplyRepository(session).stop_chain(first.thread_id) == 1
        await session.flush()
        await session.refresh(first)
        assert first.next_action_at is None
    report = await _review(session)
    assert report.answered == (first.thread_id,)
    assert report.rows == ()


@pytest.mark.parametrize("kind", [ReplyKind.AUTO_REPLY, ReplyKind.UNSUBSCRIBE])
async def test_auto_reply_and_unsubscribe(
    session: AsyncSession, filled_legal: None, kind: ReplyKind
) -> None:
    first, _ = await _chain_start(session, followup_days=[1])
    session.add(ReplyModel(thread_id=first.thread_id, kind=kind, raw_body="Synthetic reply"))
    report = await _review(session)
    assert report.answered == ()
    [row] = report.rows
    assert row.reason is (Reason.READY if kind is ReplyKind.AUTO_REPLY else Reason.CLOSED)


async def test_finished_chain_is_excluded(session: AsyncSession, filled_legal: None) -> None:
    first, _ = await _chain_start(session, followup_days=[1, 1])
    first.step = MAX_STEPS - 1
    assert (await _review(session)).rows == ()
    first.step = 1
    first.next_action_at = None
    assert (await _review(session)).rows == ()


async def test_old_price_is_visible_without_blocking_a_reminder(
    session: AsyncSession, filled_legal: None
) -> None:
    await sent_offer(session, followup_days=[1, 2])
    donor = await donor_of_the_link(session)
    donor.last_price_at = NOW - timedelta(days=151)
    [row] = (await _review(session)).rows
    assert row.stage is Stage.ADVERTISERS
    assert row.warning is Reason.PRICE
    assert row.reason is Reason.READY


async def test_removed_advertiser(session: AsyncSession, filled_legal: None) -> None:
    await sent_offer(session, followup_days=[1, 2])
    advertiser = await session.scalar(select(AdvertiserModel))
    assert advertiser is not None
    await session.delete(advertiser)
    [row] = (await _review(session)).rows
    assert row.stage is Stage.ADVERTISERS
    assert row.reason is Reason.REMOVED
    assert row.warning is None
    assert row.next_step == "Исключить снятого рекламодателя из добивок"


async def test_site_in_another_stage(session: AsyncSession, filled_legal: None) -> None:
    first, _ = await _chain_start(session, followup_days=[1])
    await _live(session, first.domain_id, Stage.SALES, status=MessageStatus.QUEUED)
    [row] = (await _review(session)).rows
    assert row.previous_id == first.id
    assert row.stage is Stage.DONORS
    assert row.reason is Reason.ROLE
    assert row.warning is None
    assert row.next_step == "Проверить переписку другого направления"
