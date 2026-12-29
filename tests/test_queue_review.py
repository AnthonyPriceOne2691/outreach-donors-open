"""Очередь Аутрича — первая причина каждого письма без изменений в базе."""

from __future__ import annotations

from dataclasses import replace
from datetime import time, timedelta
from unittest.mock import AsyncMock

import pytest
from backend.config import outreach as cfg
from backend.features.core import stages, window
from backend.features.core.domain import MessageStatus, Stage, SuppressionReason
from backend.features.core.models.advertisers import AdvertiserModel
from backend.features.core.models.domain import DomainModel
from backend.features.core.models.donor import DonorModel
from backend.features.core.models.ops import SuppressionModel
from backend.features.core.models.outreach import (
    CampaignModel,
    MessageModel,
    SenderModel,
    ThreadModel,
)
from backend.features.crawl.niche import NICHE
from backend.features.letters.chain import FIRST_STEP
from backend.features.letters.queue_review import Audience, QueueReview, Reason, queue_review
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from tests.test_letters_advertisers import NOW, as_niche, donor_of_the_link, queued_offer
from tests.test_sending_limits import _queue
from tests.test_site_role_at_send import _live

BOX = "box@mail.example.test"


async def _snapshot(session: AsyncSession) -> list[object]:
    # Выбираем столбцы напрямую, чтобы кэш ORM не скрыл изменение строки.
    result: list[object] = []
    models = (MessageModel, ThreadModel, CampaignModel, SenderModel, DonorModel, AdvertiserModel)
    for model in models:
        table = model.__table__
        rows = await session.execute(select(table).order_by(*table.primary_key.columns))
        result.append(rows.all())
    return result


async def _review(session: AsyncSession) -> QueueReview:
    await session.flush()
    before = await _snapshot(session)
    expected = await session.scalars(
        select(MessageModel.id)
        .join(CampaignModel, CampaignModel.id == MessageModel.campaign_id)
        .where(
            CampaignModel.stage.in_((Stage.DONORS, Stage.ADVERTISERS)),
            MessageModel.step == FIRST_STEP,
            MessageModel.status == MessageStatus.QUEUED,
        )
        .order_by(MessageModel.id)
    )
    ids = list(expected)
    report = await queue_review(session, now=NOW)
    assert not session.dirty
    assert not session.new
    assert not session.deleted
    assert await _snapshot(session) == before
    assert [row.message_id for row in report.rows] == ids
    assert report.total == len(ids) == sum(group.total() for group in report.counts.values())
    assert all(row.next_step.strip() for row in report.rows)
    return report


async def _donor(session: AsyncSession, letter: MessageModel) -> DonorModel:
    donor = await session.scalar(select(DonorModel).where(DonorModel.domain_id == letter.domain_id))
    assert donor is not None
    return donor


async def test_empty_queue_has_all_three_groups(session: AsyncSession) -> None:
    report = await _review(session)
    assert report.total == 0
    assert set(report.counts) == {Audience.DONORS, Audience.LINKS, Audience.NICHE}


async def test_donors_first_reason_and_priority(session: AsyncSession, filled_legal: None) -> None:
    await _queue(session, 6, [BOX])
    letters = list(await session.scalars(select(MessageModel).order_by(MessageModel.id)))
    stopped, role, rejected, excluded, template, ready = letters
    session.add(
        SuppressionModel(
            domain_id=stopped.domain_id, reason=SuppressionReason.MANUAL, stage=Stage.DONORS
        )
    )
    (await _donor(session, stopped)).review = "rejected"
    await _live(session, role.domain_id, Stage.SALES, status=MessageStatus.QUEUED)
    (await _donor(session, role)).review = "rejected"
    (await _donor(session, rejected)).review = "rejected"
    (await _donor(session, excluded)).dr = 100
    await session.execute(
        update(MessageModel)
        .where(MessageModel.id.in_([excluded.id, template.id]))
        .values(uniqueness_pct=0)
    )
    await session.execute(
        update(MessageModel).where(MessageModel.id == ready.id).values(uniqueness_pct=25)
    )
    report = await _review(session)
    assert [row.reason for row in report.rows] == [
        Reason.STOPLIST,
        Reason.ROLE,
        Reason.REJECTED,
        Reason.EXCLUDED,
        Reason.TEMPLATE,
        Reason.READY,
    ]
    assert report.counts[Audience.DONORS].total() == 6
    assert report.counts[Audience.LINKS].total() == 0
    assert report.counts[Audience.NICHE].total() == 0


@pytest.mark.parametrize("missing", [True, False])
async def test_box_absent_or_spent(
    session: AsyncSession,
    filled_legal: None,
    missing: bool,
) -> None:
    await _queue(session, 2, [] if missing else [BOX], cap=1)
    first, waiting = (await session.scalars(select(MessageModel).order_by(MessageModel.id))).all()
    first.status = MessageStatus.SENT
    first.sent_at = NOW - timedelta(minutes=10)
    first.sender_id = await session.scalar(select(SenderModel.id))
    await session.execute(
        update(MessageModel).where(MessageModel.id == waiting.id).values(uniqueness_pct=20)
    )
    report = await _review(session)
    [row] = report.rows
    assert row.reason is (Reason.NO_BOX if missing else Reason.LIMIT)
    assert row.message_id == waiting.id


async def test_direction_limit_and_followup_exclusion(
    session: AsyncSession, filled_legal: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _queue(session, 2, [BOX])
    first, second = (await session.scalars(select(MessageModel).order_by(MessageModel.id))).all()
    second.step = FIRST_STEP + 1
    await session.execute(
        update(MessageModel).where(MessageModel.id == first.id).values(uniqueness_pct=20)
    )
    monkeypatch.setitem(cfg.DIRECTION_LIMITS, Stage.DONORS.value, 0)
    [row] = (await _review(session)).rows
    assert (row.message_id, row.reason) == (first.id, Reason.LIMIT)


@pytest.mark.parametrize("gone", [False, True])
async def test_withdrawn_link_precedes_stale_price(
    session: AsyncSession, filled_legal: None, gone: bool
) -> None:
    letter = await queued_offer(session)
    donor = await donor_of_the_link(session)
    donor.last_price_at = NOW - timedelta(days=151)
    if gone:
        advertiser = await session.scalar(
            select(AdvertiserModel).where(AdvertiserModel.domain_id == letter.domain_id)
        )
        assert advertiser is not None
        advertiser.best_page_url = "https://donor.example.test/other"
    report = await _review(session)
    [row] = report.rows
    assert row.audience is Audience.LINKS
    assert row.reason is (Reason.LINK if gone else Reason.PRICE)
    assert report.counts[Audience.LINKS][row.reason] == 1


@pytest.mark.parametrize("decision", [None, False])
async def test_niche_decision_precedes_example(
    session: AsyncSession, filled_legal: None, decision: bool | None
) -> None:
    letter = await queued_offer(session)
    campaign = await session.get(CampaignModel, letter.campaign_id)
    domain = await session.get(DomainModel, letter.domain_id)
    assert campaign is not None
    assert domain is not None
    campaign.audience = NICHE
    await as_niche(session, domain, write=decision)
    report = await _review(session)
    [row] = report.rows
    assert row.audience is Audience.NICHE
    assert row.reason is (Reason.DECISION if decision is None else Reason.REJECTED)
    assert report.counts[Audience.NICHE][row.reason] == 1


async def test_missing_contact_is_visible(session: AsyncSession, filled_legal: None) -> None:
    await _queue(session, 1, [])
    [letter] = (await session.scalars(select(MessageModel))).all()
    letter.contact_id = None
    [row] = (await _review(session)).rows
    assert row.reason is Reason.ADDRESS


async def test_unread_direction_limit_requires_configuration(
    session: AsyncSession, filled_legal: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _queue(session, 1, [BOX])
    await session.execute(update(MessageModel).values(uniqueness_pct=20))
    monkeypatch.setitem(cfg.DIRECTION_LIMITS, Stage.DONORS.value, 0)
    monkeypatch.setattr(cfg, "UNREAD_LIMITS", frozenset({"OUTREACH_DONORS_DAILY_LIMIT"}))
    [row] = (await _review(session)).rows
    assert row.reason is Reason.CONFIG
    assert row.next_step == "Проверить настройку дневного лимита направления"


@pytest.mark.parametrize(
    ("body", "reason", "action"),
    [
        (
            "Regards, «ИМЯ ОТПРАВИТЕЛЯ НЕ ЗАДАНО»",
            Reason.INCOMPLETE,
            "Заполнить пропуски в письме и проверить подпись",
        ),
        (
            "Regards, Alex",
            Reason.UNSUBSCRIBE,
            "Проверить ссылку отписки и пересобрать письмо",
        ),
    ],
)
async def test_content_and_unsubscribe_precede_template(
    session: AsyncSession,
    filled_legal: None,
    monkeypatch: pytest.MonkeyPatch,
    body: str,
    reason: Reason,
    action: str,
) -> None:
    await _queue(session, 1, [])
    await session.execute(update(MessageModel).values(body=body, uniqueness_pct=0))
    monkeypatch.setattr(cfg, "UNSUBSCRIBE_URL", "")
    [row] = (await _review(session)).rows
    assert row.reason is reason
    assert row.next_step == action


@pytest.mark.parametrize(
    ("zones", "reason", "action"),
    [
        ((), Reason.ZONE, "Уточнить часовой пояс получателя"),
        (("UTC",), Reason.WINDOW, "Дождаться рабочего окна получателя"),
    ],
)
async def test_recipient_window_precedes_missing_box(
    session: AsyncSession,
    filled_legal: None,
    monkeypatch: pytest.MonkeyPatch,
    zones: tuple[str, ...],
    reason: Reason,
    action: str,
) -> None:
    await _queue(session, 1, [])
    await session.execute(update(MessageModel).values(uniqueness_pct=20))
    frame = window.SendWindow(frozenset(range(7)), time(13), time(17), spread=timedelta(0))
    policy = replace(stages.CURRENT, window=frame)
    target = stages.Recipient(Stage.DONORS, "info@donor0.example.test", zones=zones)
    monkeypatch.setattr(stages, "mail_policy", AsyncMock(return_value=policy))
    monkeypatch.setattr(stages, "recipient", AsyncMock(return_value=target))
    [row] = (await _review(session)).rows
    assert row.reason is reason
    assert row.next_step == action
