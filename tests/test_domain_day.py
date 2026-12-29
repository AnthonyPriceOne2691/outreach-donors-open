"""№58. Суточная проверка доменов и однократный учёт событий без отправки писем."""

from __future__ import annotations

import asyncio
import json
import smtplib
import socket
from datetime import UTC, date, datetime, timedelta
from threading import Lock
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from backend.features.core.models.outreach import MessageModel
from backend.features.letters.events import DeliveryEvent
from backend.features.outreach import domain_day
from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from tests.test_domain_set import _domain, _sender

BEFORE = datetime(2026, 12, 31, 20, 59, 59, 999999, tzinfo=UTC)
MIDNIGHT = datetime(2026, 12, 31, 21, tzinfo=UTC)
DOMAINS = ("child.mail.example", "mail.example", "other.example")


class _Board:
    """Общее состояние независимых клиентов с атомарным SET NX."""

    def __init__(self) -> None:
        self.data: dict[str, bytes] = {}
        self.lock = Lock()


class _Redis:
    def __init__(self, board: _Board) -> None:
        self.board = board

    def set(self, key: str, value: str, /, *, nx: bool, ex: int | None) -> bool | None:
        assert nx is True
        if key.startswith(domain_day.DAY_PREFIX):
            assert ex is not None
            assert ex >= 86400
        else:
            assert ex is None
        with self.board.lock:
            if key in self.board.data:
                return None
            self.board.data[key] = value.encode()
            return True

    def get(self, key: str, /) -> bytes | None:
        with self.board.lock:
            return self.board.data.get(key)


@pytest.fixture
async def boxes(session: AsyncSession) -> AsyncSession:
    session.add_all(
        [
            _sender(1, "MAIL.example."),
            _sender(2, "child.mail.example", enabled=False),
            _domain("mail.example"),
            _domain("other.example", paused=True),
        ]
    )
    await session.flush()
    return session


async def test_restart_reads_result_without_control_letters(
    boxes: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    board = _Board()
    forbidden = Mock(side_effect=AssertionError("Внешнее обращение при проверке доменов"))
    monkeypatch.setattr(smtplib, "SMTP", forbidden)
    monkeypatch.setattr(smtplib, "SMTP_SSL", forbidden)
    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    monkeypatch.setattr(httpx.AsyncClient, "send", forbidden)
    check = AsyncMock(return_value=[" MAIL.EXAMPLE. ", "mail.example", "notmail.example"])
    first = await domain_day.run_once(boxes, check, redis=_Redis(board), now=BEFORE)
    assert first.day == date(2026, 12, 31)
    assert first.state == "done"
    assert first.repeated is False
    assert first.domains == DOMAINS
    assert first.listed == ("mail.example",)
    check.assert_awaited_once_with(DOMAINS)
    restarted = AsyncMock()
    second = await domain_day.run_once(boxes, restarted, redis=_Redis(board), now=BEFORE)
    assert second == first.model_copy(update={"repeated": True})
    restarted.assert_not_awaited()
    assert await boxes.scalar(select(MessageModel.id).limit(1)) is None
    forbidden.assert_not_called()


async def test_moscow_midnight_opens_new_day_before_utc_midnight(boxes: AsyncSession) -> None:
    store = _Redis(_Board())
    check = AsyncMock(return_value=[])
    first = await domain_day.run_once(boxes, check, redis=store, now=BEFORE)
    second = await domain_day.run_once(boxes, check, redis=store, now=MIDNIGHT)
    later = MIDNIGHT + timedelta(hours=3)
    third = await domain_day.run_once(boxes, check, redis=store, now=later)
    assert first.day == date(2026, 12, 31)
    assert second.day == date(2027, 1, 1)
    assert second.repeated is False
    assert second.listed == ()
    assert third.day == second.day
    assert third.repeated is True
    assert check.await_count == 2


async def test_naive_time_cannot_claim_day(boxes: AsyncSession) -> None:
    board = _Board()
    check = AsyncMock()
    with pytest.raises(ValueError, match="поясом"):
        await domain_day.run_once(
            boxes, check, redis=_Redis(board), now=BEFORE.replace(tzinfo=None)
        )
    assert board.data == {}
    check.assert_not_awaited()


async def test_concurrent_worker_sees_unfinished_pass(boxes: AsyncSession) -> None:
    board = _Board()
    entered = asyncio.Event()
    release = asyncio.Event()
    competitor = AsyncMock()

    async def hold(domains: tuple[str, ...]) -> list[str]:
        assert domains == DOMAINS
        entered.set()
        await release.wait()
        return ["child.mail.example"]

    async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
        first = tasks.create_task(domain_day.run_once(boxes, hold, redis=_Redis(board), now=BEFORE))
        await entered.wait()
        try:
            other = await domain_day.run_once(boxes, competitor, redis=_Redis(board), now=BEFORE)
            assert other.repeated is True
            assert other.state == "started"
            assert other.listed is None
            competitor.assert_not_awaited()
        finally:
            release.set()
    assert first.result().listed == ("child.mail.example",)


async def test_failure_remains_visible_after_restart(boxes: AsyncSession) -> None:
    board = _Board()
    check = AsyncMock(side_effect=TimeoutError("synthetic failure"))
    with pytest.raises(TimeoutError, match="synthetic failure"):
        await domain_day.run_once(boxes, check, redis=_Redis(board), now=BEFORE)
    saved = await domain_day.run_once(boxes, check, redis=_Redis(board), now=BEFORE)
    assert saved.repeated is True
    assert saved.state == "failed"
    assert saved.error == "TimeoutError"
    assert saved.domains == DOMAINS
    assert saved.listed is None
    check.assert_awaited_once_with(DOMAINS)
    assert b"synthetic failure" not in b"".join(board.data.values())
    recovered = AsyncMock(return_value=[])
    new_day = await domain_day.run_once(boxes, recovered, redis=_Redis(board), now=MIDNIGHT)
    assert new_day.state == "done"
    recovered.assert_awaited_once_with(DOMAINS)


@pytest.mark.parametrize("missing", [None, ""])
async def test_missing_answer_is_not_a_clean_result(
    boxes: AsyncSession, missing: str | None
) -> None:
    store = _Redis(_Board())
    check = AsyncMock(return_value=missing)
    with pytest.raises(domain_day.DayError, match="список"):
        await domain_day.run_once(boxes, check, redis=store, now=BEFORE)
    previous = await domain_day.run_once(boxes, check, redis=store, now=BEFORE)
    assert previous.state == "failed"
    assert previous.listed is None
    check.assert_awaited_once_with(DOMAINS)


async def test_cancelled_check_cannot_run_again(boxes: AsyncSession) -> None:
    board = _Board()
    check = AsyncMock(side_effect=asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        await domain_day.run_once(boxes, check, redis=_Redis(board), now=BEFORE)
    previous = await domain_day.run_once(boxes, check, redis=_Redis(board), now=BEFORE)
    assert previous.state == "started"
    assert previous.repeated is True
    assert previous.listed is None
    check.assert_awaited_once_with(DOMAINS)


async def test_unavailable_store_prevents_check(boxes: AsyncSession) -> None:
    store = Mock(spec=_Redis)
    store.set.side_effect = RedisError("unavailable")
    check = AsyncMock()
    with pytest.raises(RedisError, match="unavailable"):
        await domain_day.run_once(boxes, check, redis=store, now=BEFORE)
    check.assert_not_awaited()


async def test_unconfirmed_owner_prevents_check(boxes: AsyncSession) -> None:
    store = Mock(spec=_Redis)
    store.set.return_value = True
    store.get.return_value = b"other-worker"
    check = AsyncMock()
    with pytest.raises(domain_day.DayError, match="владелец"):
        await domain_day.run_once(boxes, check, redis=store, now=BEFORE)
    check.assert_not_awaited()


@pytest.mark.parametrize("lost_write", [1, 2])
async def test_lost_redis_reply_never_repeats_pass(boxes: AsyncSession, lost_write: int) -> None:
    board = _Board()
    client = _Redis(board)
    store = Mock(wraps=client)
    writes = 0

    def lose(key: str, value: str, *, nx: bool, ex: int | None) -> bool | None:
        nonlocal writes
        result = client.set(key, value, nx=nx, ex=ex)
        writes += 1
        if writes == lost_write:
            raise RedisError("lost reply")
        return result

    store.set.side_effect = lose
    check = AsyncMock(return_value=["mail.example"])
    with pytest.raises(RedisError, match="lost reply"):
        await domain_day.run_once(boxes, check, redis=store, now=BEFORE)
    previous = await domain_day.run_once(boxes, check, redis=_Redis(board), now=BEFORE)
    assert previous.repeated is True
    if lost_write == 1:
        assert previous.state == "started"
        assert previous.listed is None
        check.assert_not_awaited()
    else:
        assert previous.state == "done"
        assert previous.listed == ("mail.example",)
        check.assert_awaited_once_with(DOMAINS)


async def test_empty_sources_need_no_probe(session: AsyncSession) -> None:
    check = AsyncMock()
    report = await domain_day.run_once(session, check, redis=_Redis(_Board()), now=BEFORE)
    assert report.state == "done"
    assert report.domains == ()
    assert report.listed == ()
    check.assert_not_awaited()


def _event(
    kind: str, number: str | None, *, soft: bool = False, status: str | None = None
) -> DeliveryEvent:
    return DeliveryEvent(
        kind=kind,
        message_id=1,
        email="recipient@fixture.example",
        event_id=number,
        soft=soft,
        status=status,
    )


def test_refusals_are_separate_and_event_ids_survive_restart() -> None:
    board = _Board()
    batch = [
        _event("deferred", "a", status="4.2.2"),
        _event("deferred", "a", status="4.2.2"),
        _event("bounce", "b", soft=True),
        _event("blocked", "c"),
        _event("bounce", "d", status="5.1.1"),
        _event("dropped", "e"),
        _event("spamreport", "f"),
        _event("delivered", "g"),
    ]
    counts = domain_day.record_events(_Redis(board), " Mail.Example. ", batch)
    assert counts == {"deferred": 1, "blocked": 2, "bounce": 1, "dropped": 1, "complaint": 1}
    assert domain_day.record_events(_Redis(board), "mail.example", batch) == {}
    conflict = [_event("bounce", "a"), _event("blocked", "d")]
    assert domain_day.record_events(_Redis(board), "child.mail.example", conflict) == {}
    rows = [json.loads(raw) for raw in board.data.values()]
    assert len(rows) == 6
    assert {row["domain"] for row in rows} == {"mail.example"}
    assert {row["reason"] for row in rows if row["kind"] == "deferred"} == {"mailbox_full"}
    assert {row["reason"] for row in rows if row["kind"] == "bounce"} == {"no_mailbox"}
    assert b"recipient@fixture.example" not in b"".join(board.data.values())


def test_events_without_id_are_independent() -> None:
    board = _Board()
    batch = [_event("deferred", None), _event("deferred", None), _event("bounce", "")]
    counts = domain_day.record_events(_Redis(board), "mail.example", batch)
    assert counts == {"deferred": 2, "bounce": 1}
    assert len(board.data) == 3


async def test_competing_event_writers_account_once() -> None:
    board = _Board()
    batch = [_event("bounce", "same-event")]
    results = await asyncio.gather(
        asyncio.to_thread(domain_day.record_events, _Redis(board), "mail.example", batch),
        asyncio.to_thread(domain_day.record_events, _Redis(board), "mail.example", batch),
    )
    assert sum(result["bounce"] for result in results) == 1
    assert len(board.data) == 1


def test_event_storage_failure_is_visible() -> None:
    store = Mock(spec=_Redis)
    store.set.side_effect = RedisError("unavailable")
    with pytest.raises(RedisError, match="unavailable"):
        domain_day.record_events(store, "mail.example", [_event("bounce", "one")])
