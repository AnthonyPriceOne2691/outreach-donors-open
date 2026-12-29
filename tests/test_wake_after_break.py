"""Возобновление рассылки после паузы с 16 декабря по 11 января.

Первые письма отправляем вручную в контрольные дни. Пять декабрьских цепочек
при лимите две добивки в сутки расходятся 11, 12 и 13 января как 2 + 2 + 1.
К 20 января подходят добивки январских первых писем. Второй шаг декабрьских
цепочек назначен через 14 дней после первого и в этот расчёт не входит.
"""

from __future__ import annotations

from datetime import UTC, datetime, time, timedelta

import pytest
from backend.api.letters.forecast_schemas import MailingForecastView
from backend.config import outreach as cfg
from backend.features.core.domain import MessageStatus, Stage
from backend.features.core.models.outreach import (
    CampaignModel,
    MessageModel,
    SenderModel,
    SendingDomainModel,
)
from backend.features.letters import followups, forecast
from backend.features.letters.sending import NoSenderError, Sending
from backend.features.letters.transport import NullTransport
from backend.features.outreach import capacity, limits, senders
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from tests.test_letters_queue import _build
from tests.test_sending_limits import _queue

PAUSE = datetime(2026, 12, 16, 10, tzinfo=UTC)
WAKE = datetime(2027, 1, 11, 10, tzinfo=UTC)
STAGE = Stage.DONORS
DAY = timedelta(days=1)
pytestmark = pytest.mark.usefixtures("filled_legal")


@pytest.fixture(autouse=True)
def _limits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(cfg.DIRECTION_LIMITS, STAGE.value, None)
    monkeypatch.setattr(cfg, "FOLLOWUP_PER_SENDER_PER_HOUR", 1)
    monkeypatch.setattr(cfg, "FOLLOWUP_PER_SENDER_PER_DAY", 2)
    monkeypatch.setattr(cfg, "FOLLOWUP_GAP_MIN", 15)
    monkeypatch.setattr(cfg, "AUTOSEND_DAYS", frozenset(range(5)))
    monkeypatch.setattr(cfg, "AUTOSEND_OPENS", time(9))
    monkeypatch.setattr(cfg, "AUTOSEND_CLOSES", time(18))
    monkeypatch.setattr(cfg, "AUTOSEND_ZONE", "UTC")


async def _paused(session: AsyncSession, *, young: bool) -> tuple[SenderModel, SendingDomainModel]:
    await _queue(session, 66, ["wake@mail.example.test"], cap=20)
    # Первый проход собирает 50 писем. Дополняем очередь оставшимися 16.
    await _build(session)
    await session.flush()
    box = (await session.scalars(select(SenderModel))).one()
    box.warmup_started_at = PAUSE - 40 * DAY
    box.warmup_first_sent_at = None if young else PAUSE - 30 * DAY
    domain = SendingDomainModel(domain=box.domain, stage=STAGE, daily_limit=30)
    session.add(domain)
    for campaign in await session.scalars(select(CampaignModel)):
        campaign.followup_days = [6, 14]
    await session.flush()
    before = Sending(session, NullTransport(), now=PAUSE - DAY)
    letters = (await session.scalars(select(MessageModel).order_by(MessageModel.id))).all()
    assert len(letters) == 66
    assert len({letter.domain_id for letter in letters}) == 66
    assert all(letter.step == 0 and letter.status is MessageStatus.QUEUED for letter in letters)
    for letter in letters[:5]:
        await before.send(letter.id)
        await session.refresh(letter)
        assert letter.next_action_at == PAUSE + 5 * DAY
    await session.refresh(box)
    assert senders.warmup_state(box, now=PAUSE).allowance == (5 if young else 20)
    senders.disable(box, "перерыв", now=PAUSE)
    domain.paused_at = PAUSE
    domain.pause_reason = "перерыв"
    await session.flush()
    assert box.paused_at == domain.paused_at == PAUSE
    paused = await capacity.capacity(session, STAGE, [(WAKE - DAY).date()])
    assert (paused.boxes, paused.days[0].letters) == (0, 0)
    with pytest.raises(NoSenderError):
        await Sending(session, NullTransport(), now=WAKE - DAY).send(letters[5].id)
    return box, domain


async def _wake(session: AsyncSession, *, young: bool, restart: bool) -> SenderModel:
    box, domain = await _paused(session, young=young)
    first = senders.first_letter(box)
    assert first is not None
    if restart:
        senders.enable(box, now=WAKE)
        assert senders.first_letter(box) is None
    else:
        senders.resume(box)
        assert senders.first_letter(box) == first
    await session.flush()
    closed = await forecast.forecast(session, STAGE, days=1, back=0, now=WAKE)
    assert closed.today.left.total() == 0
    assert MailingForecastView.of(closed).senders[0].refused_short == limits.DOMAIN_PAUSED
    domain.paused_at = None
    domain.pause_reason = None
    await session.flush()
    return box


async def _followups(session: AsyncSession, now: datetime, expected: int) -> None:
    async def run(minutes: int) -> followups.PassReport:
        return await followups.send_due(
            session, transport=NullTransport(), limit=50, now=now + timedelta(minutes=minutes)
        )

    # Через 30 минут даже самая долгая пауза ящика прошла, но час ещё занят.
    first = await run(0)
    assert first.sent == 1
    hourly = await run(30)
    assert hourly.sent == 0
    assert hourly.capped.total() == 0
    if expected == 2:
        assert hourly.postponed > 0
    later = await run(91)
    assert first.sent + later.sent == expected
    daily = await run(121)
    assert daily.sent == 0
    if now == WAKE:
        assert hourly.postponed == 4
        assert daily.capped.total() == 3
        pending = await session.scalars(
            select(MessageModel.next_action_at).where(
                MessageModel.step == 0, MessageModel.next_action_at.is_not(None)
            )
        )
        assert list(pending) == [datetime(2027, 1, 12, tzinfo=UTC)] * 3


async def _first_letters(session: AsyncSession, now: datetime, expected: int) -> None:
    queued = await session.scalars(
        select(MessageModel.id)
        .where(MessageModel.step == 0, MessageModel.status == MessageStatus.QUEUED)
        .order_by(MessageModel.id)
    )
    ids = list(queued)
    assert len(ids) > expected
    postman = Sending(session, NullTransport(), now=now.replace(hour=14))
    for message_id in ids[:expected]:
        outcome = await postman.send(message_id)
        assert outcome.real is False
    with pytest.raises(NoSenderError):
        await postman.send(ids[expected])


async def _check_day(session: AsyncSession, now: datetime, first: int, due: int) -> None:
    prediction = await forecast.forecast(session, STAGE, days=2, back=0, now=now)
    view = MailingForecastView.of(prediction)
    screen = await capacity.capacity(session, STAGE, [now.date()])
    assert screen.days[0].letters == prediction.today.capacity == view.today.allowance == first
    assert prediction.days[0].planned == view.days[0].planned_first == first
    assert prediction.days[0].followups == view.days[0].followups_due == due
    assert view.senders[0].allowance_today == view.today.remaining_first == first
    await _followups(session, now, due)
    await _first_letters(session, now, first)
    after = await forecast.forecast(session, STAGE, days=1, back=0, now=now.replace(hour=15))
    actual = MailingForecastView.of(after).today
    assert (actual.sent_first, actual.sent_followups, actual.remaining_first) == (first, due, 0)
    assert after.days[0].planned == after.days[0].followups == 0


@pytest.mark.parametrize(
    ("young", "restart", "expected"),
    [
        pytest.param(False, False, (20, 20, 20), id="warm-resume"),
        pytest.param(True, False, (20, 20, 20), id="young-resume"),
        pytest.param(True, True, (5, 10, 20), id="young-restart"),
        pytest.param(False, True, (5, 10, 20), id="warm-restart"),
    ],
)
async def test_wake_after_break(
    session: AsyncSession, young: bool, restart: bool, expected: tuple[int, int, int]
) -> None:
    """При снятии паузы календарные дни разгона продолжаются даже у ящика от 15 декабря.

    При новом включении ступени по два дня дают 5, 10 и 20 на дни 1, 3 и 10.
    """
    box = await _wake(session, young=young, restart=restart)
    initial = await forecast.forecast(session, STAGE, days=10, back=0, now=WAKE)
    assert tuple(initial.days[i].capacity for i in (0, 2, 9)) == expected
    assert [day.followups for day in initial.days[:3]] == [2, 2, 1]
    await _check_day(session, WAKE, expected[0], 2)
    await session.refresh(box)
    if restart:
        assert senders.first_letter(box) == WAKE
    await _followups(session, WAKE + DAY, 2)
    await _check_day(session, WAKE + 2 * DAY, expected[1], 1)
    await _check_day(session, WAKE + 9 * DAY, expected[2], 2)
