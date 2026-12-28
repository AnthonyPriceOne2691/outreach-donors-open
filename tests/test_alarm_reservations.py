"""Отказ при подготовке резерва тревоги и повтор после нового подтверждения."""

from __future__ import annotations

import json
import logging
from dataclasses import replace

import pytest
from backend.features.ops import alarm_feed
from backend.features.ops.alarm_feed import Feed
from backend.shared import alerts
from tests import test_alarm_feed as feed_cases
from tests.test_alarm_feed import SERP, BotRequests, _assert_confirmed
from tests.test_mail_watch_seams import QUIET, TOLD, FakeRedis

# Общие фикстуры ленты с изолированным Redis и подставным HTTP-транспортом.
told_redis = feed_cases.told_redis
bot_requests = feed_cases.bot_requests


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
