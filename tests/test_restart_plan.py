"""Первый день на синтетических ящиках. Ожидания рассчитаны вручную."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta, timezone

import pytest
from backend.config import outreach as cfg
from backend.features.core.domain import MessageStatus, SenderStatus, Stage
from backend.features.core.models.donor import ContactModel
from backend.features.core.models.outreach import MessageModel, SenderModel, SendingDomainModel
from backend.features.letters import queue_review
from backend.features.letters.restart_plan import RestartPlan, restart_plan
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from tests.conftest import FILLED, make_donor
from tests.test_due_review import _snapshot
from tests.test_followups import _chain_start
from tests.test_sending_limits import _queue

START = datetime(2026, 12, 29, 8, tzinfo=UTC)
STAGE = Stage.DONORS


@pytest.fixture(autouse=True)
def _policy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(cfg.DIRECTION_LIMITS, STAGE.value, None)
    monkeypatch.setattr(cfg, "AUTOSEND_ZONE", "Europe/Berlin")
    monkeypatch.setattr(cfg, "AUTOSEND_GAP_MIN", 15)
    monkeypatch.setattr(cfg, "FOLLOWUP_GAP_MIN", 15)
    monkeypatch.setattr(cfg, "FOLLOWUP_PER_SENDER_PER_DAY", 2)
    monkeypatch.setattr(cfg, "FOLLOWUP_PER_SENDER_PER_HOUR", 10)


async def _plan(session: AsyncSession, start: date = START) -> RestartPlan:
    await session.flush()
    before = await _snapshot(session)
    result = await restart_plan(session, STAGE, start=start)
    assert await _snapshot(session) == before
    assert not session.dirty
    assert not session.new
    assert not session.deleted
    return result


async def _letters(session: AsyncSession, count: int, boxes: int) -> list[MessageModel]:
    emails = [f"box{i}@mail-{i}.example.test" for i in range(boxes)]
    await _queue(session, count, emails, cap=20)
    letters = list(await session.scalars(select(MessageModel).order_by(MessageModel.id)))
    for letter in letters:
        letter.body = (
            f"Hello, advertising rates? {FILLED['OUTREACH_POSTAL_ADDRESS']} "
            f"{FILLED['OUTREACH_UNSUBSCRIBE_URL']}"
        )
        letter.uniqueness_pct = 85.0
    await session.flush()
    return letters


def _sent(letter: MessageModel, box: SenderModel, at: datetime) -> None:
    letter.status = MessageStatus.SENT
    letter.sender_id = box.id
    letter.sent_at = at
    letter.next_action_at = None


async def _twelve_box_letters(session: AsyncSession) -> list[MessageModel]:
    """Четыре письма для истории и 80 отдельных адресатов для очереди."""
    history = await _letters(session, 4, 12)
    assert len(history) == 4
    campaign_id = history[0].campaign_id
    assert campaign_id is not None
    emails: list[str] = []
    for number in range(80):
        host = f"restart-donor-{number}.example.test"
        email = f"editor@{host}"
        await make_donor(session, host, email=email)
        emails.append(email)
    await session.flush()
    contacts = await session.scalars(
        select(ContactModel).where(ContactModel.email.in_(emails)).order_by(ContactModel.id)
    )
    recipients = list(contacts)
    assert len(recipients) == 80
    assert len({contact.email for contact in recipients}) == 80
    for contact in recipients:
        session.add(
            MessageModel(
                campaign_id=campaign_id,
                domain_id=contact.domain_id,
                contact_id=contact.id,
                status=MessageStatus.QUEUED,
                step=history[0].step,
                subject=history[0].subject,
                body=history[0].body,
                uniqueness_pct=85.0,
                idempotency_key=f"restart:{campaign_id}:{contact.id}",
            )
        )
    await session.flush()
    return list(await session.scalars(select(MessageModel).order_by(MessageModel.id)))


async def test_twelve_boxes_by_hand(session: AsyncSession, filled_legal: None) -> None:
    """Два новых по 5, два на третьей ступени по 15, два полных по 20.

    Два выключенных, два на паузе, два чужого этапа дают ноль.
    Из двух полных только первый молчал с начала 16 декабря.
    """
    letters = await _twelve_box_letters(session)
    assert len(letters) == 84
    assert len({letter.id for letter in letters}) == 84
    assert len({letter.domain_id for letter in letters}) == 84
    assert len({letter.contact_id for letter in letters}) == 84
    boxes = list(await session.scalars(select(SenderModel).order_by(SenderModel.id)))
    assert len(boxes) == 12
    for i, box in enumerate(boxes):
        box.stage = STAGE
        box.enabled = True
        box.status = SenderStatus.FREE
        box.daily_cap = 20
        box.warmup_started_at = START - timedelta(days=60)
        box.warmup_first_sent_at = START - timedelta(days=30)
        if i < 2:
            box.warmup_first_sent_at = None
        elif i < 4:
            box.warmup_first_sent_at = START - timedelta(days=4)
        elif i in (6, 7):
            box.enabled = False
        elif i in (8, 9):
            box.status = SenderStatus.PAUSED
        elif i >= 10:
            box.stage = Stage.SALES
    boundary = datetime(2026, 12, 16, tzinfo=UTC)
    _sent(letters[0], boxes[4], boundary - timedelta(seconds=1))
    _sent(letters[1], boxes[5], boundary)
    _sent(letters[2], boxes[6], boundary - timedelta(days=1))
    _sent(letters[3], boxes[8], boundary - timedelta(days=1))
    await session.flush()
    midnight = START.replace(hour=0)
    review = await queue_review.queue_review(session, now=midnight)
    assert review.total == 80
    assert review.counts[queue_review.Audience.DONORS] == {queue_review.Reason.READY: 80}
    result = await _plan(session, START.date())
    assert result.start == datetime(2026, 12, 29, tzinfo=UTC)
    assert [row.sender_id for row in result.boxes] == [box.id for box in boxes[:10]]
    assert [row.allowance for row in result.boxes[:6]] == [5, 5, 15, 15, 20, 20]
    assert [row.sent for row in result.boxes] == [0] * 10
    assert [row.first for row in result.boxes] == [5, 5, 15, 15, 20, 20, 0, 0, 0, 0]
    assert result.first == 80
    assert result.followups == 0
    assert result.silent_full == (boxes[4].email,)
    assert result.closed is None


async def test_limits_and_spent(
    session: AsyncSession, filled_legal: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    letters = await _letters(session, 12, 2)
    boxes = list(await session.scalars(select(SenderModel).order_by(SenderModel.id)))
    for box in boxes:
        box.warmup_started_at = None
    _sent(letters[0], boxes[0], START - timedelta(hours=2))
    domain = SendingDomainModel(domain=boxes[0].domain, stage=STAGE, daily_limit=3)
    session.add(domain)
    boxes[1].enabled = False
    result = await _plan(session)
    assert result.first == 2
    assert result.boxes[0].sent == 1
    assert result.silent_full == ()
    monkeypatch.setitem(cfg.DIRECTION_LIMITS, STAGE.value, 2)
    assert (await _plan(session)).first == 1
    domain.paused_at = START
    assert (await _plan(session)).first == 0


@pytest.mark.parametrize("start", [date(2027, 1, 2), START.replace(hour=17)])
async def test_closed_day_or_hour(session: AsyncSession, filled_legal: None, start: date) -> None:
    await _letters(session, 2, 1)
    first, _ = await _chain_start(session, followup_days=[1])
    first.next_action_at = START - timedelta(days=1)
    result = await _plan(session, start)
    assert result.closed
    assert result.first == 0
    assert result.followups == 0


async def test_last_hour_and_utc(session: AsyncSession, filled_legal: None) -> None:
    await _letters(session, 10, 1)
    local = START.replace(hour=16).astimezone(timezone(timedelta(hours=10)))
    result = await _plan(session, local)
    assert result.start == START.replace(hour=16)
    assert result.first == 4
    assert result.silent_full == ()


async def test_window_ends_at_utc_midnight(
    session: AsyncSession, filled_legal: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """В Лос-Анджелесе окно ещё открыто. Вторая добивка поместится только завтра."""
    monkeypatch.setattr(cfg, "AUTOSEND_ZONE", "America/Los_Angeles")
    first, _ = await _chain_start(session, followup_days=[1])
    second, _ = await _chain_start(session, host="second.example.test", followup_days=[1])
    assert first.sender_id is not None
    second.sender_id = first.sender_id
    midnight = datetime(2026, 12, 30, tzinfo=UTC)
    first.next_action_at = midnight - timedelta(minutes=10)
    second.next_action_at = midnight - timedelta(minutes=5)
    late = midnight - timedelta(minutes=30)
    result = await _plan(session, late)
    assert result.closed is None
    assert result.followups == 1
    assert result.first == 0
    first.next_action_at = midnight
    second.next_action_at = midnight + timedelta(seconds=1)
    assert (await _plan(session, late)).followups == 0


async def test_domain_released_during_day(session: AsyncSession, filled_legal: None) -> None:
    """В 08:00 ящиков ещё нет, в 08:15 единственный домен заканчивает выдержку."""
    await _letters(session, 1, 1)
    [box] = list(await session.scalars(select(SenderModel)))
    box.warmup_started_at = None
    release = START + timedelta(minutes=15)
    domain = SendingDomainModel(
        domain=box.domain,
        stage=STAGE,
        daily_limit=20,
        young_until=release,
    )
    session.add(domain)
    await session.flush()
    before = await queue_review.queue_review(session, now=START)
    assert before.total == 1
    assert before.rows[0].reason is queue_review.Reason.NO_BOX
    after = await queue_review.queue_review(session, now=release)
    assert after.rows[0].reason is queue_review.Reason.READY
    result = await _plan(session)
    assert result.first == 1
    assert result.boxes[0].first == 1
    domain.paused_at = START
    assert (await _plan(session)).first == 0


@pytest.mark.parametrize(
    ("hour", "minute", "expected"),
    [(16, 30, 2), (16, 45, 1), (16, 46, 0), (17, 0, 0), (17, 15, 0)],
)
async def test_domain_release_at_window_end(
    session: AsyncSession, filled_legal: None, hour: int, minute: int, expected: int
) -> None:
    """До окончания выдержки письма не расходуют время рабочего окна."""
    await _letters(session, 4, 1)
    [box] = list(await session.scalars(select(SenderModel)))
    box.warmup_started_at = None
    session.add(
        SendingDomainModel(
            domain=box.domain,
            stage=STAGE,
            daily_limit=20,
            young_until=START.replace(hour=hour, minute=minute),
        )
    )
    result = await _plan(session)
    assert result.first == expected
    assert result.boxes[0].first == expected


async def test_domain_release_beside_open_domain(
    session: AsyncSession,
    filled_legal: None,
) -> None:
    """За последние полчаса открытый ящик успеет два письма, второй только одно."""
    await _letters(session, 4, 2)
    boxes = list(await session.scalars(select(SenderModel).order_by(SenderModel.id)))
    for box in boxes:
        box.warmup_started_at = None
    session.add(
        SendingDomainModel(
            domain=boxes[1].domain,
            stage=STAGE,
            daily_limit=20,
            young_until=START.replace(hour=16, minute=45),
        )
    )
    result = await _plan(session, START.replace(hour=16, minute=30))
    assert [box.first for box in result.boxes] == [2, 1]
    assert result.first == 3


async def test_actual_first_pause(session: AsyncSession, filled_legal: None) -> None:
    letters = await _letters(session, 4, 1)
    [box] = list(await session.scalars(select(SenderModel)))
    late = START.replace(hour=16, minute=44)
    _sent(letters[0], box, late - timedelta(minutes=1))
    assert (await _plan(session, late)).first == 0


async def test_followups_keep_their_box_and_due_time(
    session: AsyncSession, filled_legal: None
) -> None:
    first, _ = await _chain_start(session, followup_days=[1])
    assert first.sender_id is not None
    for i in range(4):
        message, _ = await _chain_start(session, host=f"due-{i}.example.test", followup_days=[1])
        message.sender_id = first.sender_id
        message.next_action_at = START + timedelta(minutes=i)
    first.next_action_at = START - timedelta(days=13)
    result = await _plan(session)
    assert result.first == 0
    assert result.followups == 2
    assert {box.sender_id for box in result.boxes if box.followups} == {first.sender_id}
    first.sender_id = None
    for letter in (await session.scalars(select(MessageModel))).all():
        if letter.id != first.id:
            letter.next_action_at = START.replace(hour=17)
    assert (await _plan(session)).followups == 0


async def test_hourly_limit_and_actual_rest(
    session: AsyncSession, filled_legal: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, _ = await _chain_start(session, followup_days=[1])
    first.next_action_at = START
    recent, _ = await _chain_start(session, host="recent.example.test", followup_days=[1])
    recent.sender_id = first.sender_id
    recent.next_action_at = None
    recent.step = 1
    late = START.replace(hour=16, minute=55)
    recent.sent_at = late - timedelta(minutes=1)
    assert (await _plan(session, late)).followups == 0
    recent.sent_at = late - timedelta(minutes=40)
    monkeypatch.setattr(cfg, "FOLLOWUP_PER_SENDER_PER_HOUR", 1)
    assert (await _plan(session, late)).followups == 0
    monkeypatch.setattr(cfg, "FOLLOWUP_PER_SENDER_PER_HOUR", 2)
    assert (await _plan(session, late)).followups == 1
    monkeypatch.setattr(cfg, "FOLLOWUP_PER_SENDER_PER_HOUR", 0)
    assert (await _plan(session, late)).followups == 0


async def test_first_letter_delays_followup(session: AsyncSession, filled_legal: None) -> None:
    first, _ = await _chain_start(session, followup_days=[1])
    first.next_action_at = START
    waiting, _ = await _chain_start(session, host="waiting.example.test", followup_days=[1])
    waiting.status = MessageStatus.QUEUED
    waiting.sender_id = None
    waiting.sent_at = None
    waiting.next_action_at = None
    waiting.uniqueness_pct = 85.0
    for box in (await session.scalars(select(SenderModel))).all():
        box.enabled = box.id == first.sender_id
    result = await _plan(session, START.replace(hour=16, minute=45))
    assert result.first == 1
    assert result.followups == 0


async def test_sales_have_their_own_plan(session: AsyncSession) -> None:
    with pytest.raises(ValueError, match="доноров и рекламодателей"):
        await restart_plan(session, Stage.SALES, start=START)
