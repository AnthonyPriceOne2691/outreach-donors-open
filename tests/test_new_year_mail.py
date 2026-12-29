"""Почта Аутрича на границе 2026 и 2027 годов. Все адресаты синтетические."""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from backend.config import filters as filters_cfg
from backend.config import outreach as cfg
from backend.features.core.domain import DonorStatus, MessageStatus, ReplyKind, Stage
from backend.features.core.models.domain import DomainModel
from backend.features.core.models.donor import DonorModel
from backend.features.core.models.outreach import MessageModel, SenderModel
from backend.features.core.window import Pace, SendWindow
from backend.features.donors.price_freshness import PriceState, fresh_until, price_is
from backend.features.letters import forecast
from backend.features.letters.forecast_plan import Clock, Mailboxes, Supply, plan
from backend.features.letters.offer_standing import _stale_price
from backend.features.outreach import followup_caps
from backend.features.outreach.capacity import Rooms
from backend.features.outreach.repository import OutreachRepository
from backend.features.replies import classify, outcome
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from tests.test_reply_kinds import AUTO_SUBMITTED, reply
from tests.test_sending_limits import _queue

START = datetime(2026, 12, 28, 10, tzinfo=UTC)
NEW_YEAR = datetime(2027, 1, 1, tzinfo=UTC)
SECOND = timedelta(seconds=1)
PLUS_THREE = timezone(timedelta(hours=3))


@pytest.mark.parametrize(
    ("notice", "phrase", "human"),
    [
        (
            "I am currently out of the office. I will be back on January 5.",
            "back on January 5",
            "Please send the draft back on January 5. Which topic did you choose?",
        ),
        (
            "Я в отпуске до 11 января 15:00.",
            "до 11 января 15:00",
            "Пришлите статью до 11 января 15:00. Какую тему вы выбрали?",
        ),
    ],
)
def test_january_absence_keeps_the_address_open(notice: str, phrase: str, human: str) -> None:
    """Отпуск узнаётся по тексту или заголовку. Одна дата не отменяет живой ответ."""
    for incoming in (reply(notice), reply(phrase, headers=AUTO_SUBMITTED)):
        verdict = classify.classify(incoming)
        assert verdict.kind is ReplyKind.AUTO_REPLY
        assert not classify.stops_chain(verdict.kind)
        for stage in (Stage.DONORS, Stage.ADVERTISERS):
            decision = outcome.decide(verdict.kind, None, stage=stage)
            assert not decision.stop_chain
            assert not decision.mark_contact_dead
            assert not decision.suppress_email

    assert phrase in human
    actual = classify.classify(reply(human))
    assert actual.kind is ReplyKind.HUMAN
    assert classify.stops_chain(actual.kind)


def test_new_year_forecast_has_one_followup_in_the_open_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Срок в пятницу до открытия окна переносится на 09:00 того же дня."""
    monkeypatch.setattr(cfg, "FOLLOWUP_PER_SENDER_PER_HOUR", 2)
    window = SendWindow(frozenset(range(5)), time(9), time(17), timedelta(0))
    clock = Clock(window, ZoneInfo("UTC"), Pace(timedelta(minutes=15)))
    due = NEW_YEAR.replace(hour=8, minute=59)
    chains = forecast._StageChains(
        due={due.date(): {1: 1}},
        clock=clock,
        cap=2,
        arrivals={1: [(due, 1)]},
        busy={},
        recent={},
    )
    scheduled, first = forecast._schedule(chains, START, 7)
    rooms = Rooms({"mail.example.test": (20,)}, {"mail.example.test": 20})
    boxes = Mailboxes(left=rooms, capacity=20, later=lambda _day: rooms)
    days, _ = plan(START, 7, clock, boxes, Supply(200), scheduled)

    assert [day.day for day in days] == [
        date(2026, 12, 28),
        date(2026, 12, 29),
        date(2026, 12, 30),
        date(2026, 12, 31),
        date(2027, 1, 1),
        date(2027, 1, 2),
        date(2027, 1, 3),
    ]
    assert first == {1: NEW_YEAR.replace(hour=9)}
    assert days[4].sending
    assert [day.followups for day in days] == [0, 0, 0, 0, 1, 0, 0]
    assert [day.sending for day in days] == [True, True, True, True, True, False, False]


@pytest.mark.parametrize("zone", [UTC, PLUS_THREE], ids=["utc", "plus-three"])
async def test_daily_limits_reset_at_utc_midnight(session: AsyncSession, zone: timezone) -> None:
    """В 02:59:59 +03 ещё действует декабрьский предел, в 03:00:00 он обновляется."""
    await _queue(session, 1, ["box@mail.example.test"])
    box = (await session.scalars(select(SenderModel))).one()
    letter = (await session.scalars(select(MessageModel))).one()
    letter.sender_id = box.id
    letter.status = MessageStatus.SENT
    letter.sent_at = NEW_YEAR - timedelta(hours=5)
    session.add(
        MessageModel(
            campaign_id=letter.campaign_id,
            domain_id=letter.domain_id,
            sender_id=box.id,
            idempotency_key="donors:year-end.example.test:1",
            step=1,
            status=MessageStatus.SENT,
            sent_at=NEW_YEAR - timedelta(hours=1),
        )
    )
    await session.flush()
    repo = OutreachRepository(session)
    before = (NEW_YEAR - SECOND).astimezone(zone)
    after = NEW_YEAR.astimezone(zone)

    assert followup_caps.day_start(before) == datetime(2026, 12, 31, tzinfo=UTC)
    assert await repo.sent_today(now=before, first_only=True) == {box.id: 1}
    assert await followup_caps.today_by_box(session, before) == {box.id: 1}
    assert await followup_caps.today_of(session, box.id, before) == 1
    assert await followup_caps.wait(session, box.id, before, cap=1) == SECOND

    assert followup_caps.day_start(after) == NEW_YEAR
    assert await repo.sent_today(now=after, first_only=True) == {}
    assert await followup_caps.today_by_box(session, after) == {}
    assert await followup_caps.today_of(session, box.id, after) == 0
    assert await followup_caps.wait(session, box.id, after, cap=1) is None


async def test_price_freshness_across_new_year(session: AsyncSession) -> None:
    """На самой границе срока цена свежая, через секунду требуется перезапрос."""
    domain = DomainModel(host="price-year.example.test")
    session.add(domain)
    await session.flush()
    donor = DonorModel(
        domain_id=domain.id,
        status=DonorStatus.SUITABLE,
        review="accepted",
        last_price=Decimal("150"),
        last_price_currency="USD",
        last_price_at=datetime(2025, 12, 29, 12, tzinfo=UTC),
    )
    session.add(donor)
    await session.flush()

    async def check(moment: datetime, *, fresh: bool) -> None:
        statement = select(
            price_is(PriceState.FRESH, moment), price_is(PriceState.STALE, moment)
        ).where(DonorModel.domain_id == domain.id)
        row = (await session.execute(statement)).one()
        assert tuple(row) == (fresh, not fresh)
        refusal = await _stale_price(session, domain.host, moment)
        assert (refusal is None) is fresh

    await check(NEW_YEAR, fresh=False)
    donor.last_price_at = NEW_YEAR - timedelta(days=filters_cfg.PRICE_TTL_DAYS)
    await session.flush()
    assert fresh_until(donor) == NEW_YEAR
    await check(NEW_YEAR - SECOND, fresh=True)
    await check(NEW_YEAR, fresh=True)
    await check(NEW_YEAR + SECOND, fresh=False)
