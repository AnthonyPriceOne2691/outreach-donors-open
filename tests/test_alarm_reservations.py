"""Отказ при подготовке резерва тревоги и повтор после нового подтверждения."""

from __future__ import annotations

import json
import logging
from dataclasses import replace
from datetime import UTC, datetime
from unittest.mock import Mock

import pytest
from backend.features.ops import alarm_feed, alarm_redis
from backend.features.ops.alarm_feed import Feed
from backend.shared import alerts
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import WatchError
from tests import test_alarm_feed as feed_cases
from tests.test_alarm_feed import SERP, BotRequests, _assert_confirmed
from tests.test_alarm_redis_fakes import FakePipeline
from tests.test_mail_watch_seams import QUIET, TOLD, FakeRedis

# Общие фикстуры ленты с изолированным Redis и подставным HTTP-транспортом.
told_redis = feed_cases.told_redis
bot_requests = feed_cases.bot_requests

NOW = datetime(2026, 12, 27, 12, tzinfo=UTC)


def _store(redis: FakeRedis) -> alarm_redis.Store:
    return alarm_redis.Store(
        connection=Mock(return_value=redis),
        key="test:told",
        noted="test:notes",
        pending="test:pending",
        escalated="test:escalated",
    )


@pytest.mark.parametrize("applied", [False, True], ids=["not-written", "written"])
def test_exec_disconnect_wrapped_by_watch_is_unknown(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, *, applied: bool
) -> None:
    """Поломка — обрыв EXEC под WATCH считается обычным конфликтом и разрешает повтор."""
    redis = FakeRedis()
    store = _store(redis)
    owner = alarm_redis.reservation("a" * 32, NOW)
    redis.lose_reply[SERP.code] = applied
    execute = FakePipeline.execute

    def disconnected(pipe: FakePipeline) -> list[object]:
        try:
            return execute(pipe)
        except RedisConnectionError as exc:
            raise WatchError("synthetic-disconnect") from exc

    monkeypatch.setattr(FakePipeline, "execute", disconnected)
    caplog.set_level(logging.WARNING, logger=alarm_redis.__name__)
    result = store.claim(SERP.code, owner, known_here=False, closing=False, now=NOW)
    assert result is alarm_redis.Claim.UNKNOWN
    assert redis.prepared == redis.claims == [(SERP.code, owner)]
    assert redis.writes == 1
    assert redis.hashes == ({store.pending: {SERP.code: owner}} if applied else {})
    [record] = [item for item in caplog.records if item.name == alarm_redis.__name__]
    assert record.levelno == logging.WARNING
    assert "EXEC" in record.getMessage()
    assert "WatchError" in record.getMessage()
    assert record.exc_info is None
    assert "synthetic-disconnect" not in caplog.text
    assert owner not in caplog.text


def test_changed_owner_blocks_entire_group_before_send() -> None:
    """Поломка — смена владельца одного резерва допускает отправку всей группы."""
    redis = FakeRedis()
    store = _store(redis)
    first = alarm_redis.reservation("a" * 32, NOW)
    second = alarm_redis.reservation("b" * 32, NOW)
    foreign = alarm_redis.reservation("c" * 32, NOW)
    owners = {SERP.code: first, QUIET.code: second}
    for code, owner in owners.items():
        result = store.claim(code, owner, known_here=False, closing=False, now=NOW)
        assert result is alarm_redis.Claim.CONFIRMED
    redis.hashes[store.pending][QUIET.code] = foreign
    assert store.begin_send(owners, NOW) is False
    assert redis.writes == 2
    assert redis.hashes == {store.pending: {SERP.code: first, QUIET.code: foreign}}
    assert store.begin_send({SERP.code: first}, NOW) is True
    assert redis.hashes[store.sending] == {SERP.code: first}
    assert redis.hashes[store.pending][QUIET.code] == foreign


@pytest.mark.parametrize("phase", ["pending", "sending"])
def test_owner_changes_during_result_write(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, phase: str
) -> None:
    """Поломка — после конфликта WATCH старый владелец снимает чужой резерв или пишет итог."""
    redis = FakeRedis()
    store = _store(redis)
    first = alarm_redis.reservation("a" * 32, NOW)
    second = alarm_redis.reservation("b" * 32, NOW)
    foreign = alarm_redis.reservation("c" * 32, NOW)
    owners = {SERP.code: first, QUIET.code: second}
    for code, owner in owners.items():
        result = store.claim(code, owner, known_here=False, closing=False, now=NOW)
        assert result is alarm_redis.Claim.CONFIRMED
    assert store.begin_send(owners, NOW) is True
    assert redis.writes == 3
    changed_key = store.pending if phase == "pending" else store.sending
    execute = FakePipeline.execute
    attempts: list[set[str]] = []

    def change_owner(pipe: FakePipeline) -> list[object]:
        attempts.append(set(pipe.watched))
        if len(attempts) == 1:
            redis.hashes[changed_key][SERP.code] = foreign
        return execute(pipe)

    monkeypatch.setattr(FakePipeline, "execute", change_owner)
    caplog.set_level(logging.WARNING, logger=alarm_redis.__name__)
    changes = alarm_redis.Changes(
        told={SERP.code: SERP.title, QUIET.code: QUIET.title},
        notes={code: alarm_redis.Note(since=NOW, item=code) for code in owners},
        changed=set(owners),
        release=owners,
        escalations=set(owners),
    )
    assert store.write(changes, bot_set=True) is True
    assert attempts == [{store.pending, store.sending}] * 2
    assert redis.writes == 5
    assert "конфликт записи результата" in caplog.text
    assert "сменился владелец резерва" in caplog.text
    assert redis.hashes[store.pending] == {SERP.code: foreign if phase == "pending" else first}
    assert redis.hashes[store.sending] == {SERP.code: foreign if phase == "sending" else first}
    assert redis.hashes[store.key] == {QUIET.code: QUIET.title}
    assert redis.hashes[store.escalated] == {QUIET.code: "1"}
    assert set(redis.hashes[store.noted]) == {QUIET.code}
    assert store.read(bot_set=True) == (
        {QUIET.code: QUIET.title},
        {QUIET.code: alarm_redis.Note(since=NOW, item=QUIET.code)},
        set(),
    )


def _assert_refused(feed: Feed, redis: FakeRedis, requests: BotRequests) -> None:
    assert requests == []
    assert redis.hashes == {}
    assert feed.told == {}
    assert feed.notes == {}
    assert feed.uncertain == {}
    assert feed.unsaved is False


@pytest.mark.parametrize("abort", [False, True], ids=["before-execute", "exec-aborted"])
async def test_serp_refusal_before_write_requires_new_confirmation(
    told_redis: FakeRedis,
    bot_requests: BotRequests,
    caplog: pytest.LogCaptureFixture,
    *,
    abort: bool,
) -> None:
    """Подготовленная команда без исполнения и явная отмена не создают резерва."""
    feed = alarm_feed.Feed()
    caplog.set_level(logging.WARNING, logger=alarm_feed.__name__)
    if abort:
        told_redis.abort.add(SERP.code)
    else:
        told_redis.refuse.add(SERP.code)
    await feed.tell([SERP])

    _assert_refused(feed, told_redis, bot_requests)
    assert len(told_redis.prepared) == 1
    first = told_redis.prepared[0]
    assert first[0] == SERP.code
    assert first[1]
    assert told_redis.claims == ([first] if abort else [])
    assert told_redis.writes == int(abort)
    assert "резерв не записан" in caplog.text
    assert "исход записи резерва неизвестен" not in caplog.text

    await feed.tell([SERP])
    await feed.tell([SERP])

    assert len(told_redis.prepared) == 2
    second = told_redis.prepared[1]
    assert second[1] != first[1]
    assert told_redis.claims == ([first, second] if abort else [second])
    _assert_confirmed(feed, told_redis, bot_requests)


@pytest.mark.parametrize("warm", [False, True], ids=["initial-read", "reserve-read"])
async def test_serp_read_refusal_never_sends_without_reserve(
    told_redis: FakeRedis, bot_requests: BotRequests, *, warm: bool
) -> None:
    """Недоступность Redis до записи не разрешает отправку с пустым владельцем."""
    feed = alarm_feed.Feed()
    if warm:
        await feed.tell([])
    told_redis.down = True
    await feed.tell([SERP])
    await feed.tell([SERP])

    _assert_refused(feed, told_redis, bot_requests)
    assert told_redis.prepared == []
    assert told_redis.claims == []
    assert told_redis.writes == 0

    told_redis.down = False
    await feed.tell([SERP])
    await feed.tell([SERP])
    assert len(told_redis.claims) == 1
    _assert_confirmed(feed, told_redis, bot_requests)


@pytest.mark.parametrize("applied", [True, False], ids=["written", "not-written"])
async def test_serp_refusal_then_uncertain_write_stops_retries(
    told_redis: FakeRedis,
    bot_requests: BotRequests,
    caplog: pytest.LogCaptureFixture,
    *,
    applied: bool,
) -> None:
    """Одинаковая ошибка соединения до execute и внутри него требует разных решений."""
    caplog.set_level(logging.WARNING, logger=alarm_feed.__name__)
    feed = alarm_feed.Feed()
    told_redis.refuse.add(SERP.code)
    await feed.tell([SERP])
    _assert_refused(feed, told_redis, bot_requests)
    assert told_redis.claims == []

    caplog.clear()
    told_redis.lose_reply[SERP.code] = applied
    await feed.tell([SERP])
    assert len(told_redis.prepared) == 2
    first, second = told_redis.prepared
    assert first[1] != second[1]
    assert told_redis.claims == [second]
    uncertain = {SERP.code: second[1]}
    pending = uncertain if applied else {}
    assert feed.uncertain == uncertain
    assert "исход записи резерва неизвестен" in caplog.text
    assert bot_requests == []

    caplog.clear()
    for found in ([SERP], [], [], [SERP], [SERP]):
        await feed.tell(found)
        assert told_redis.prepared == [first, second]
        assert told_redis.claims == [second]
        assert told_redis.writes == 1
        assert bot_requests == []
        assert feed.uncertain == uncertain
        assert feed.told == {}
        assert feed.notes == {}
        assert told_redis.hashes.get(alarm_feed.pending_key(), {}) == pending
        assert alarm_feed.told_key() not in told_redis.hashes
        assert alarm_feed.notes_key() not in told_redis.hashes
    assert "до сверки" in caplog.text


async def test_serp_refusal_does_not_authorize_a_foreign_reserve(
    told_redis: FakeRedis, bot_requests: BotRequests
) -> None:
    feed = alarm_feed.Feed()
    told_redis.refuse.add(SERP.code)
    await feed.tell([SERP])
    _assert_refused(feed, told_redis, bot_requests)
    key = alarm_feed.pending_key()
    told_redis.hashes[key] = {SERP.code: "another-owner"}
    await feed.tell([SERP])

    assert bot_requests == []
    assert told_redis.hashes == {key: {SERP.code: "another-owner"}}
    assert told_redis.claims == []
    assert feed.told == {}
    assert feed.notes == {}

    del told_redis.hashes[key]
    await feed.tell([SERP])
    assert len(told_redis.claims) == 1
    assert told_redis.claims[0][1] != "another-owner"
    _assert_confirmed(feed, told_redis, bot_requests)


async def test_serp_prewrite_refusal_keeps_other_alarm_of_same_kind_independent(
    told_redis: FakeRedis, bot_requests: BotRequests
) -> None:
    other = replace(QUIET, kind=SERP.kind)
    feed = alarm_feed.Feed()
    told_redis.refuse.add(SERP.code)
    await feed.tell([SERP, other])

    assert len(bot_requests) == 1
    request, pending = bot_requests[0]
    assert json.loads(request.content)["text"] == f"{alerts.SOURCE}: {TOLD}"
    assert [code for code, _ in told_redis.claims] == [other.code]
    assert pending == {other.code: told_redis.claims[0][1]}
    assert feed.told == {other.code: other.title}
    assert set(feed.notes) == {other.code}
    assert feed.uncertain == {}
    assert alarm_feed.pending_key() not in told_redis.hashes

    await feed.tell([other, SERP])
    await feed.tell([SERP, other])
    assert len(bot_requests) == 2
    assert [code for code, _ in told_redis.claims] == [other.code, SERP.code]
    assert bot_requests[1][1] == {SERP.code: told_redis.claims[1][1]}
    assert set(feed.told) == {other.code, SERP.code}
    assert alarm_feed.pending_key() not in told_redis.hashes


async def test_serp_prewrite_refusal_of_recovery_preserves_previous_success(
    told_redis: FakeRedis, bot_requests: BotRequests
) -> None:
    feed = alarm_feed.Feed()
    await feed.tell([SERP])
    _assert_confirmed(feed, told_redis, bot_requests)
    saved = {key: dict(values) for key, values in told_redis.hashes.items()}
    notes = dict(feed.notes)
    told_redis.refuse.add(SERP.code)
    for _ in range(alarm_feed.QUIET_PASSES):
        await feed.tell([])

    assert len(bot_requests) == 1
    assert len(told_redis.prepared) == 2
    assert len(told_redis.claims) == 1
    assert told_redis.hashes == saved
    assert feed.told == {SERP.code: SERP.title}
    assert feed.notes == notes
    assert feed.uncertain == {}

    await feed.tell([])
    await feed.tell([])
    assert len(bot_requests) == 2
    assert len(told_redis.claims) == 2
    assert told_redis.claims[-1][1] != told_redis.prepared[1][1]
    request, pending = bot_requests[-1]
    assert pending == {SERP.code: told_redis.claims[-1][1]}
    assert "прошло: Выдача пуста" in json.loads(request.content)["text"]
    assert feed.told == {}
    assert feed.notes == {}
    assert told_redis.hashes == {}
