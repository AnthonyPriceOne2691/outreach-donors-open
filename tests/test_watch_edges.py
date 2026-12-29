"""Границы фонового разбора, резервов тревог и повторной передачи лида.

Внешние вызовы заменены локальными наблюдателями. Две сессии тестовой базы
воспроизводят завершение сделки между чтением и повторной попыткой записи.
"""

from __future__ import annotations

import sys
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from backend.api.replies import lead_kommo_api
from backend.features.core.domain import ReplyKind, Stage
from backend.features.core.models.domain import DomainModel
from backend.features.core.models.lead_kommo import LeadKommoModel
from backend.features.core.models.outreach import CampaignModel, ReplyModel, ThreadModel
from backend.features.lead_kommo import handoff, jobs
from backend.features.letters import dns_return
from backend.features.ops import alarm_feed, alarm_redis
from backend.features.ops.alarm_feed import Feed
from backend.features.ops.alarms import Alarm, Kind
from backend.features.sales.kommo_types import NewLead
from backend.workers import reaper
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from tests.test_mail_watch_seams import FakeRedis
from tests.test_send_race import committed_sessions

NOW = datetime(2026, 12, 12, 9, 17, tzinfo=UTC)
DEADLINE = NOW + timedelta(seconds=alarm_redis.RESERVATION_SEC)
KIND = Kind("Недоступные источники")
ALPHA = Alarm("source:a", "Alpha", "Нет ответа", kind=KIND, item="Alpha")
BETA = Alarm("source:b", "Beta", "Нет ответа", kind=KIND, item="Beta")
GAMMA = Alarm("source:c", "Gamma", "Нет ответа", kind=KIND, item="Gamma")


@pytest.mark.parametrize("failure", ["clock", "return"])
async def test_dns_failure_does_not_defer_other_jobs(
    failure: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Поломка — сбой расписания или возврата DNS прерывает разбор резервов и писем лиду."""
    engine = SimpleNamespace(dispose=AsyncMock())
    factory = Mock(side_effect=lambda: nullcontext(AsyncMock(spec=AsyncSession)))
    monkeypatch.setattr(reaper, "storage", SimpleNamespace(DSN="synthetic"))
    monkeypatch.setattr(reaper, "create_async_engine", Mock(return_value=engine))
    monkeypatch.setattr(reaper, "async_sessionmaker", Mock(return_value=factory))
    empty = SimpleNamespace(resumed=0, stopped=0, unknown=0)
    runs = AsyncMock(return_value=empty)
    crawls = AsyncMock(return_value=empty)
    monkeypatch.setattr(reaper, "recover", runs)
    monkeypatch.setattr(reaper, "recover_crawls", crawls)
    clock = Mock(return_value=0.0)
    if failure == "clock":
        clock.side_effect = RuntimeError("dns-clock")
    schedule = reaper.Sparse(reaper.DNS_RETURN_INTERVAL_SEC, clock=clock)
    monkeypatch.setattr(reaper, "DNS_RETURN", schedule)
    returned = AsyncMock(side_effect=RuntimeError("dns-return"))
    expired = AsyncMock(return_value=0)
    released = AsyncMock()
    monkeypatch.setattr(dns_return, "return_letters", returned)
    monkeypatch.setattr(reaper.usage_holds, "expire", expired)
    monkeypatch.setattr(reaper.lead_letters_cfg, "any_enabled", lambda: False)
    monkeypatch.setattr("backend.workers.lead_letter_jobs.release_pass", released)

    await reaper.sweep()

    runs.assert_awaited_once()
    crawls.assert_awaited_once()
    clock.assert_called_once_with()
    assert f"dns-{failure}" in caplog.text
    expired.assert_awaited_once()
    held_session = expired.await_args.args[0]
    held_session.commit.assert_awaited_once_with()
    released.assert_awaited_once_with(factory)
    engine.dispose.assert_awaited_once_with()
    if failure == "return":
        returned.assert_awaited_once()
        failed_session = returned.await_args.args[0]
        assert failed_session is not held_session
        failed_session.commit.assert_not_called()
    else:
        returned.assert_not_called()


async def test_sales_import_failure_still_runs_kommo(monkeypatch: pytest.MonkeyPatch) -> None:
    """Поломка — ошибка ленивого импорта Продаж пропускает повтор сделок рекламодателей."""
    retry = AsyncMock()
    monkeypatch.setattr(jobs, "retry_pass", retry)
    monkeypatch.setitem(sys.modules, "backend.features.sales.handoff_jobs", None)

    with pytest.raises(ModuleNotFoundError, match="handoff_jobs"):
        await reaper.retry_handoffs()

    retry.assert_awaited_once_with()


async def test_sales_pass_failure_still_runs_kommo(monkeypatch: pytest.MonkeyPatch) -> None:
    """Поломка — исключение внутри прохода Продаж отменяет Kommo или теряется для цикла."""
    order: list[str] = []

    async def sales() -> None:
        order.append("sales")
        raise RuntimeError("sales failed")

    async def kommo() -> None:
        order.append("kommo")

    monkeypatch.setattr("backend.features.sales.handoff_jobs.retry_pass", sales)
    monkeypatch.setattr(jobs, "retry_pass", kommo)
    with pytest.raises(RuntimeError, match="sales failed"):
        await reaper.retry_handoffs()

    assert order == ["sales", "kommo"]


@pytest.fixture
def channel(monkeypatch: pytest.MonkeyPatch) -> tuple[FakeRedis, AsyncMock]:
    redis = FakeRedis()
    send = AsyncMock(return_value=True)
    monkeypatch.setattr(alarm_feed, "connection", lambda: redis)
    monkeypatch.setattr(alarm_feed, "_bot_set", lambda: True)
    monkeypatch.setattr(alarm_feed, "alerts_cfg", SimpleNamespace(TELEGRAM_CHAT_ID="test"))
    monkeypatch.setattr(alarm_feed, "send_alert", send)
    monkeypatch.setattr(alarm_feed, "wall_clock", lambda: NOW)
    return redis, send


async def test_expired_owner_cannot_send_a_second_alarm(
    channel: tuple[FakeRedis, AsyncMock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Поломка — обработчик с истёкшим резервом отправляет тревогу вслед за новым владельцем."""
    redis, send = channel
    old = Feed("edges")
    other = Feed(old.name)
    await old.tell([])
    await other.tell([])
    reserved = old._reserve([ALPHA.code])
    assert set(reserved) == {ALPHA.code}
    pending = alarm_feed.pending_key(old.name)
    assert redis.hashes[pending] == reserved
    monkeypatch.setattr(alarm_feed, "wall_clock", lambda: DEADLINE)
    assert alarm_redis.expired(reserved[ALPHA.code], DEADLINE)
    assert await old._deliver("просрочено", reserved) is None
    send.assert_not_called()
    assert f"{pending}:sending" not in redis.hashes

    await other.tell([ALPHA])
    assert await old._deliver("повтор", reserved) is None
    await old.tell([ALPHA])
    await Feed(old.name).tell([ALPHA])

    send.assert_awaited_once()
    assert ALPHA.title in send.await_args.args[0]
    assert len(redis.claims) == 2
    assert redis.claims[-1][1] != reserved[ALPHA.code]
    assert redis.hashes[alarm_feed.told_key(old.name)] == {ALPHA.code: ALPHA.title}
    assert pending not in redis.hashes
    assert f"{pending}:sending" not in redis.hashes


async def test_expired_sending_does_not_repeat_after_restart(
    channel: tuple[FakeRedis, AsyncMock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Поломка — истечение срока после потери ответа разрешает вторую отправку без сверки."""
    redis, send = channel
    feed = Feed("edges")
    send.side_effect = TimeoutError("lost response")
    with pytest.raises(TimeoutError, match="lost response"):
        await feed.tell([ALPHA])
    pending = alarm_feed.pending_key(feed.name)
    held = dict(redis.hashes[pending])
    assert set(held) == {ALPHA.code}
    assert redis.hashes[f"{pending}:sending"] == held
    send.side_effect = None
    monkeypatch.setattr(alarm_feed, "wall_clock", lambda: DEADLINE)
    restarted = Feed(feed.name)
    await restarted.tell([ALPHA])
    await feed.tell([ALPHA])
    await restarted.tell([ALPHA])

    send.assert_awaited_once()
    assert restarted.uncertain == {ALPHA.code: "sending"}
    assert restarted.told == {}
    assert redis.hashes[pending] == held
    assert redis.hashes[f"{pending}:sending"] == held


async def test_partial_reservation_does_not_close_the_whole_group(
    channel: tuple[FakeRedis, AsyncMock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Поломка — частичное «прошло» удаляет чужой резерв и забывает непринятую часть группы."""
    redis, send = channel
    feed = Feed("edges")
    neighbor = Feed(feed.name)
    group = [ALPHA, BETA, GAMMA]
    await feed.tell(group)
    await neighbor.tell(group)
    send.assert_awaited_once()
    assert all(one.item in send.await_args.args[0] for one in group)
    note = feed.notes[BETA.code]
    reserved = neighbor._reserve([BETA.code], closing=True)
    assert set(reserved) == {BETA.code}
    pending = alarm_feed.pending_key(feed.name)
    told = alarm_feed.told_key(feed.name)
    notes = alarm_feed.notes_key(feed.name)
    saved = redis.hashes[notes][BETA.code]

    for _ in range(alarm_feed.QUIET_PASSES):
        await feed.tell([])
    assert send.await_count == 2
    partial = send.await_args.args[0]
    assert partial.startswith("прошло")
    assert partial.index(ALPHA.item) < partial.index(GAMMA.item)
    assert BETA.item not in partial
    assert feed.told == {BETA.code: BETA.title}
    assert feed.notes == {BETA.code: note}
    assert feed.ended == {BETA.code: NOW}
    assert redis.hashes[told] == feed.told
    assert redis.hashes[notes] == {BETA.code: saved}
    assert redis.hashes[pending] == reserved
    await feed.tell([])
    assert send.await_count == 2

    monkeypatch.setattr(alarm_feed, "wall_clock", lambda: DEADLINE)
    await feed.tell([])
    await feed.tell([])
    assert send.await_count == 3
    last = send.await_args.args[0]
    assert last.startswith("прошло")
    assert BETA.title in last
    assert ALPHA.item not in last
    assert GAMMA.item not in last
    assert feed.told == {}
    assert feed.notes == {}
    assert redis.hashes == {}


async def _advertiser_reply(session: AsyncSession) -> ReplyModel:
    domain = DomainModel(host="watch.example.test")
    campaign = CampaignModel(stage=Stage.ADVERTISERS, name="Тест повтора")
    session.add_all([domain, campaign])
    await session.flush()
    thread = ThreadModel(domain_id=domain.id, campaign_id=campaign.id, contact_id=None)
    session.add(thread)
    await session.flush()
    reply = ReplyModel(
        thread_id=thread.id,
        kind=ReplyKind.HUMAN,
        raw_body="Synthetic reply",
        from_email="lead@watch.example.test",
        subject="Synthetic lead",
    )
    session.add(reply)
    await session.commit()
    return reply


@pytest.mark.parametrize("race", ["cached", "insert"])
async def test_completed_lead_wins_the_retry_race(
    race: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Поломка — устаревшая строка или конкурентная вставка ведёт ко второй сделке."""
    monkeypatch.setattr(handoff, "enabled", lambda: True)
    queued = AsyncMock(return_value=True)
    monkeypatch.setattr(jobs, "queue_soon", queued)
    lead = NewLead(
        email="lead@watch.example.test",
        site="watch.example.test",
        hypothesis="",
        name="Test",
        note="Synthetic lead",
    )
    monkeypatch.setattr(handoff, "new_lead", AsyncMock(return_value=lead))
    gateway = Mock()
    gateway.create_complex_lead = AsyncMock(return_value=SimpleNamespace(id=731))
    alert = AsyncMock(return_value=True)
    start = handoff.start
    async with committed_sessions() as factory, factory() as button, factory() as worker:
        reply = await _advertiser_reply(button)
        assert reply.thread_id is not None
        thread_id = reply.thread_id

        async def finish() -> None:
            winner = await start(worker, reply, by="worker", now=NOW)
            assert winner is not None
            await worker.commit()
            result = await handoff.process(worker, winner.id, gateway, alert, now=NOW)
            assert result["state"] == handoff.State.DONE.value
            assert result["kommo_lead_id"] == 731

        if race == "cached":
            cached = await start(button, reply, by="button", now=NOW)
            assert cached is not None
            await button.commit()
            await finish()
            assert cached.state == handoff.State.PENDING.value
            assert cached.kommo_lead_id is None
        else:

            async def after_miss(
                session: AsyncSession,
                answer: ReplyModel,
                *,
                by: str,
                now: datetime,
            ) -> LeadKommoModel | None:
                assert session is button
                await finish()
                return await start(session, answer, by=by, now=now)

            monkeypatch.setattr(handoff, "start", after_miss)

        sent = await lead_kommo_api.send_again(button, reply, by="button")
        assert sent.code == handoff.State.DONE.value
        assert not sent.moved
        assert "731" in sent.words
        queued.assert_not_called()
        async with factory() as check:
            query = select(LeadKommoModel).where(LeadKommoModel.thread_id == thread_id)
            [row] = (await check.scalars(query)).all()
            assert (row.state, row.kommo_lead_id, row.attempts) == ("done", 731, 1)
            assert row.due_at is None
            await handoff.process(check, row.id, gateway, alert, now=NOW)
        gateway.create_complex_lead.assert_awaited_once_with(lead)
        alert.assert_not_called()


async def test_failed_commit_never_queues_the_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    """Поломка — задание попадает в очередь до фиксации повтора, хотя запись отклонена."""
    monkeypatch.setattr(handoff, "enabled", lambda: True)
    queued = AsyncMock(return_value=True)
    monkeypatch.setattr(jobs, "queue_soon", queued)
    async with committed_sessions() as factory:
        async with factory() as session:
            reply = await _advertiser_reply(session)
            assert reply.thread_id is not None
            thread_id = reply.thread_id
            row = await handoff.start(session, reply, by="worker", now=NOW)
            assert row is not None
            row.state = handoff.State.FAILED.value
            row.due_at = None
            await session.commit()
            row_id = row.id

            async def refuse_commit() -> None:
                await session.flush()
                assert row.state == handoff.State.PENDING.value
                assert row.due_at is not None
                raise SQLAlchemyError("commit refused")

            monkeypatch.setattr(session, "commit", refuse_commit)
            with pytest.raises(SQLAlchemyError, match="commit refused"):
                await lead_kommo_api.send_again(session, reply, by="button")
            queued.assert_not_called()

        async with factory() as check:
            saved = await handoff.of_thread(check, thread_id)
            assert saved is not None
            assert saved.id == row_id
            assert saved.state == handoff.State.FAILED.value
            assert saved.due_at is None
            assert saved.kommo_lead_id is None
        queued.assert_not_called()
