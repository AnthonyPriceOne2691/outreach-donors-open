"""Возобновление автоотправки после паузы 16.12.2026–12.01.2027 на тестовой базе."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from backend.config import sales as sales_cfg
from backend.features.core.domain import MessageStatus
from backend.features.letters.transport import MaybeSentError, Outgoing
from backend.features.sales import auto_lines, autosend, autosend_jobs, stoplist_leads
from backend.features.sales.models import LeadStatus, SalesStoplistModel
from sqlalchemy.ext.asyncio import AsyncSession
from tests import test_sales_send_world as w
from tests.test_mail_accounts import _ByStage
from tests.test_mail_identity import Recording
from tests.test_sales_autosend import (
    JANE,
    OLGA,
    SECOND_BOX,
    _letters,
    _status,
    _weekdays_nine_to_five,
)
from tests.test_sales_autosend_watch import _passes
from tests.test_sales_send import _seen, _transports

BEFORE = datetime(2026, 12, 16, 9, tzinfo=UTC)
RESUME = datetime(2027, 1, 12, 9, tzinfo=UTC)
TOMORROW = RESUME + timedelta(days=1)


@pytest.fixture
async def world(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> w.World:
    found = await w.world(session, monkeypatch)
    monkeypatch.setattr(sales_cfg, "AUTOSEND", True)
    _weekdays_nine_to_five(monkeypatch)
    return found


async def test_last_unknown_after_restart_alarms_once_without_resending(
    session: AsyncSession, world: w.World, monkeypatch: pytest.MonkeyPatch
) -> None:
    [letter] = await _letters(session, world, JANE)
    attempts: list[str] = []
    alerts: list[str] = []

    class Silent(Recording):
        async def send(self, outgoing: Outgoing) -> str:
            attempts.append(outgoing.to)
            raise MaybeSentError("почта не ответила")

    source = _ByStage(sales=Silent(), donors=Recording(), advertisers=Recording())

    async def alert(text: str) -> bool:
        alerts.append(text)
        return True

    async def on_test_base(now: datetime) -> autosend.Pass:
        return await autosend.run(session, source, now=now)

    monkeypatch.setattr(autosend_jobs, "send_alert", alert)
    _passes(monkeypatch, on_test_base)
    await autosend_jobs.tick(now=BEFORE, watch=autosend_jobs.Watch())
    assert attempts == [JANE]
    assert await _status(session, letter) is MessageStatus.SENDING
    # Захват пользуется часами базы. Переносим его отметку на часы стенда.
    letter.updated_at = BEFORE
    await session.commit()

    # После паузы у процесса нет памяти о декабрьской передаче.
    watch = autosend_jobs.Watch()
    for minutes in (0, 5, 14):
        await autosend_jobs.tick(now=RESUME + timedelta(minutes=minutes), watch=watch)
    assert alerts == []
    await autosend_jobs.tick(now=RESUME + timedelta(minutes=15), watch=watch)
    [alarm] = alerts
    assert alarm.startswith("тревога:")
    assert f"исход письма №{letter.id} неизвестен" in alarm
    assert "16.12 09:00 UTC" in alarm
    assert "при письмах в окне" not in alarm
    for minutes in (16, 40, 60):
        await autosend_jobs.tick(now=RESUME + timedelta(minutes=minutes), watch=watch)
    assert alerts == [alarm]
    assert attempts == [JANE]
    assert await _status(session, letter) is MessageStatus.SENDING
    assert letter.sent_at is None


async def test_disabled_box_explains_the_wait_on_screen(
    session: AsyncSession, world: w.World
) -> None:
    [letter] = await _letters(session, world, JANE)
    assert (await autosend.facts(session, BEFORE)).due
    world.sales_box.enabled = False
    await session.commit()
    source = _transports()

    found = await autosend.run(session, source, now=RESUME)
    screen = await auto_lines.autosend_line(session, RESUME)

    assert found.sent == {}
    assert found.stopped is not None
    assert found.stopped in screen.line
    assert "ящик" in screen.line.lower()
    assert any(word in screen.line.lower() for word in ("выключ", "отключ", "нет включ"))
    assert auto_lines.reason_head(found.stopped) in screen.short
    assert source.asked == []
    assert await _status(session, letter) is MessageStatus.QUEUED


async def test_lowering_the_daily_cap_counts_the_morning_letter(
    session: AsyncSession, world: w.World
) -> None:
    world.sales_box.daily_cap = 3
    first, second = await _letters(session, world, JANE, OLGA)
    assert (await autosend.facts(session, BEFORE)).due
    source = _transports()
    morning = await autosend.run(session, source, now=RESUME)
    assert morning.sent == {first.id: w.SALES_BOX}
    noon = RESUME + timedelta(hours=3)
    assert (await autosend.facts(session, noon)).due
    world.sales_box.daily_cap = 1
    await session.commit()

    for hour in (0, 2):
        after = await autosend.run(session, source, now=noon + timedelta(hours=hour))
        assert (after.sent, after.stop) == ({}, autosend.Stop.CAP)
    assert [item.to for item in _seen(source)] == [JANE]
    assert await _status(session, second) is MessageStatus.QUEUED
    tomorrow = await autosend.run(session, source, now=TOMORROW)
    assert tomorrow.sent == {second.id: w.SALES_BOX}
    assert [item.to for item in _seen(source)] == [JANE, OLGA]


async def test_lead_closed_after_build_keeps_the_reason_and_never_sends(
    session: AsyncSession, world: w.World
) -> None:
    lead = await w.lead(session, world.hypothesis_id, JANE)
    [letter] = await _letters(session, world)
    assert (await autosend.facts(session, BEFORE)).waiting.ids == (letter.id,)
    session.add(SalesStoplistModel(email=JANE))
    await session.flush()
    assert await stoplist_leads.close(session, now=RESUME) == 1
    await session.commit()
    await session.refresh(lead)
    assert lead.status is LeadStatus.REJECTED
    source = _transports()

    found = await autosend.run(session, source, now=RESUME)

    assert (found.sent, found.stop) == ({}, autosend.Stop.EMPTY)
    assert source.asked == []
    assert await _status(session, letter) is MessageStatus.STOPPED
    assert letter.failure_reason is not None
    assert "лида сняли после сборки письма" in letter.failure_reason
    assert "стоп-лист" in letter.failure_reason.lower()
    assert letter.sent_at is None


async def test_window_closes_during_first_delivery_second_waits_until_tomorrow(
    session: AsyncSession, world: w.World, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = await _letters(session, world, JANE, OLGA)
    await w.mailbox(session, SECOND_BOX)
    assert (await autosend.facts(session, BEFORE)).waiting.ids == (first.id, second.id)
    elapsed = 0.0

    class Slow(Recording):
        async def send(self, outgoing: Outgoing) -> str:
            nonlocal elapsed
            result = await super().send(outgoing)
            elapsed += 2.0
            return result

    mail = Slow()
    source = _ByStage(sales=mail, donors=Recording(), advertisers=Recording())
    # Подменяем только часы прохода. Часы цикла asyncio остаются штатными.
    monkeypatch.setattr(autosend, "monotonic", lambda: elapsed, raising=False)
    start = RESUME.replace(hour=15, minute=59, second=59)
    today = await autosend.run(session, source, now=start)

    assert list(today.sent) == [first.id]
    assert today.refused == {}
    assert today.stop is None
    assert [item.to for item in mail.seen] == [JANE]
    assert await _status(session, second) is MessageStatus.QUEUED
    assert second.sender_id is None
    assert second.sent_at is None
    closed = await autosend.run(session, source, now=start + timedelta(seconds=2))
    assert (closed.sent, closed.stop) == ({}, autosend.Stop.OUTSIDE)
    tomorrow = await autosend.run(session, source, now=TOMORROW)
    assert list(tomorrow.sent) == [second.id]
    assert [item.to for item in mail.seen] == [JANE, OLGA]
