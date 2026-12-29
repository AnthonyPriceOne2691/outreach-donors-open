"""Мощность текущего дня сохраняет письма, ушедшие до паузы домена."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from backend.api.letters.forecast_schemas import MailingForecastView
from backend.config import outreach as cfg
from backend.features.core.domain import MessageStatus, Stage
from backend.features.core.models.outreach import MessageModel, SenderModel, SendingDomainModel
from backend.features.letters import forecast, mailbox
from backend.features.outreach import capacity, limits
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from tests.test_sending_limits import _queue

NOW = datetime(2026, 10, 21, 12, tzinfo=UTC)
STAGE = Stage.DONORS
DOMAIN = "mail-a.example.test"


async def _check_day(
    session: AsyncSession, waiting: MessageModel, box: SenderModel, *, expected: int
) -> None:
    await session.flush()
    found = await forecast.forecast(session, STAGE, days=2, back=0, now=NOW)
    view = MailingForecastView.of(found)
    choice = await mailbox.choose(session, waiting, stage=STAGE, thread_sender_id=None, now=NOW)
    assert found.today.sent == view.today.sent_first == 4
    assert found.today.capacity == view.today.allowance == expected
    assert found.days[0].capacity == view.days[0].capacity_first == expected
    assert found.today.left.total() == view.today.remaining_first == expected - 4
    assert view.queued_first == 1
    assert view.days[0].planned_first == min(1, expected - 4)
    [sender] = view.senders
    assert sender.id == box.id
    assert sender.sent_today == 4
    if expected == 4:
        assert choice.sender is None
        assert limits.DOMAIN_PAUSED in choice.refusal
        assert sender.refused_short == limits.DOMAIN_PAUSED
        assert view.days[1].capacity_first == 0
    else:
        assert choice.sender is box
        assert sender.refused is None
        assert view.days[1].capacity_first == expected


async def test_four_letters_then_domain_pause_and_resume(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(cfg.DIRECTION_LIMITS, STAGE.value, None)
    await _queue(session, 5, [f"first@{DOMAIN}"], cap=10)
    box = (await session.scalars(select(SenderModel))).one()
    box.warmup_started_at = None
    domain = SendingDomainModel(domain=DOMAIN, stage=STAGE, daily_limit=8)
    session.add(domain)
    letters = (await session.scalars(select(MessageModel).order_by(MessageModel.id))).all()
    assert len(letters) == 5
    for letter in letters[:4]:
        letter.sender_id = box.id
        letter.status = MessageStatus.SENT
        letter.sent_at = NOW - timedelta(hours=1)
    waiting = letters[4]
    await _check_day(session, waiting, box, expected=8)
    domain.paused_at = NOW
    domain.pause_reason = "проверка"
    await _check_day(session, waiting, box, expected=4)
    domain.paused_at = None
    domain.pause_reason = None
    await _check_day(session, waiting, box, expected=8)


@pytest.mark.parametrize(
    ("direction", "expected", "left"),
    [(None, 14, 8), (9, 9, 3), (3, 6, 0)],
)
def test_paused_domain_keeps_its_letters_beside_an_open_domain(
    monkeypatch: pytest.MonkeyPatch, direction: int | None, expected: int, left: int
) -> None:
    monkeypatch.setitem(cfg.DIRECTION_LIMITS, STAGE.value, direction)
    boxes = [
        SenderModel(
            id=i,
            domain=name,
            email=f"box{i}@{name}",
            stage=STAGE,
            enabled=True,
            daily_cap=10,
        )
        for i, name in enumerate((DOMAIN, DOMAIN, "mail-b.example.test"), start=1)
    ]
    domain = SendingDomainModel(domain=DOMAIN, stage=STAGE, daily_limit=8, paused_at=NOW)
    found = capacity.today(
        boxes,
        stage=STAGE,
        sent={1: 3, 2: 1, 3: 2},
        domains={DOMAIN: domain},
        cuts={},
        now=NOW,
    )
    assert (found.sent, found.capacity, found.left.total()) == (6, expected, left)
    assert DOMAIN not in found.left.boxes
    assert found.sent + found.left.total() == found.capacity


def test_domain_limit_lowered_below_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(cfg.DIRECTION_LIMITS, STAGE.value, None)
    box = SenderModel(
        id=1,
        domain=DOMAIN,
        email=f"first@{DOMAIN}",
        stage=STAGE,
        enabled=True,
        daily_cap=10,
    )
    domain = SendingDomainModel(domain=DOMAIN, stage=STAGE, daily_limit=2)
    found = capacity.today(
        [box],
        stage=STAGE,
        sent={1: 4},
        domains={DOMAIN: domain},
        cuts={},
        now=NOW,
    )
    assert (found.sent, found.capacity, found.left.total()) == (4, 4, 0)
    tomorrow = NOW.date() + timedelta(days=1)
    assert capacity.day_capacity([box], {DOMAIN: domain}, STAGE, None, tomorrow) == 2
