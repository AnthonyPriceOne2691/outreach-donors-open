"""Лента тревог сторожа (`ops/alarm_feed.py`): сказанное — по ленте и по каналу, чужое и зависшее
в Redis (ревью #234).

- Сказанное строкой журнала — не сказанное в Telegram. Бот задан позже или сменён чат, процесс
  сторожа перезапущен — у нового канала свой пустой хэш сказанного, и действующая тревога
  приходит туда один раз, а не молчит, пока не кончится и не вернётся.
- Значение в хэше не UTF-8 (чужая запись) — проход сторожа не падает.
- Запись в Redis не удалась — до конца прохода лента Redis не ждёт; дописывает следующий проход.
- Две ленты процесса разбора — сторожа и бота продаж — сказанного не делят (воспроизведение
  сессии продаж: с общим хэшем бот говорил «прошло» о тревоге сторожа, которая идёт). Имена лент
  сервиса не повторяются, лента без имени одна: третья `Feed()` без имени краснит здесь.
"""

from __future__ import annotations

import ast
import asyncio
import json
import logging
from collections.abc import Iterator
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from backend.config import alerts as alerts_cfg
from backend.features.ops import alarm_feed, alarm_redis
from backend.features.ops.alarm_feed import Feed
from backend.features.ops.alarms import Alarm, Kind, cause, no_cause
from backend.features.sales.agent import notify
from backend.shared import alerts
from backend.workers import reaper
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import WatchError
from tests.test_mail_watch_seams import GONE, QUIET, TOLD, FakePipeline, FakeRedis

CHAT = "made-up-chat-1"

#: Код сервиса: в нём ищутся ленты (`Feed(...)`) — тесты заводят свои сколько угодно.
SERVICE = Path(__file__).resolve().parent.parent / "backend"


@pytest.fixture
def told_redis(monkeypatch: pytest.MonkeyPatch) -> FakeRedis:
    """Redis сказанного — подделкой (вместо щита `tests/conftest.py`)."""
    redis = FakeRedis()
    monkeypatch.setattr(alarm_feed, "connection", lambda: redis)
    return redis


@pytest.fixture
def channels(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """Куда ушли слова ленты: («журнал» или чат Telegram, текст). Как настоящий `send_alert`:
    бот не задан — строка журнала и `False`; задан — Telegram принял."""
    said: list[tuple[str, str]] = []

    async def send(text: str) -> bool:
        if alerts_cfg.TELEGRAM_BOT_TOKEN and alerts_cfg.TELEGRAM_CHAT_ID:
            said.append((alerts_cfg.TELEGRAM_CHAT_ID, text))
            return True
        said.append(("журнал", text))
        return False

    monkeypatch.setattr(alarm_feed, "send_alert", send)
    return said


def _bot(monkeypatch: pytest.MonkeyPatch, chat: str) -> None:
    """Владелец задал бота (или сменил чат); процесс сторожа перезапускается после этого."""
    monkeypatch.setattr(alerts_cfg, "TELEGRAM_BOT_TOKEN", "made-up-token")
    monkeypatch.setattr(alerts_cfg, "TELEGRAM_CHAT_ID", chat)


def _restarted(feed: Feed) -> Feed:
    """Лента процесса после перезапуска: имя — как в коде сервиса, память пустая."""
    return Feed(feed.name)


async def test_a_bot_set_up_later_gets_the_active_alarm_once(
    channels: list[tuple[str, str]], told_redis: FakeRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    await alarm_feed.Feed().tell([QUIET])  # бот не задан — строка журнала
    _bot(monkeypatch, "made-up-chat-1")

    for _ in range(2):  # перезапуск с ботом, затем ещё один
        await alarm_feed.Feed().tell([QUIET])

    assert channels == [("журнал", TOLD), ("made-up-chat-1", TOLD)]


async def test_a_new_chat_gets_the_active_alarm_once(
    channels: list[tuple[str, str]], told_redis: FakeRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    _bot(monkeypatch, "made-up-chat-1")
    await alarm_feed.Feed().tell([QUIET])
    _bot(monkeypatch, "made-up-chat-2")

    for _ in range(2):  # перезапуск с новым чатом, затем ещё один
        await alarm_feed.Feed().tell([QUIET])

    assert channels == [("made-up-chat-1", TOLD), ("made-up-chat-2", TOLD)]


async def test_a_foreign_value_in_the_hash_does_not_stop_the_watch(
    channels: list[tuple[str, str]], told_redis: FakeRedis
) -> None:
    """Заголовок в хэше не UTF-8 — знаки с заменой, а не `UnicodeDecodeError` (это не
    `RedisError`, и он ронял бы каждый проход сторожа вместе с тревогами доноров)."""
    told_redis.hashes[alarm_feed.told_key()] = {QUIET.code: b"\xd0B\xff"}
    feed = alarm_feed.Feed()

    for _ in range(alarm_feed.QUIET_PASSES):
        await feed.tell([])

    assert channels == [("журнал", "прошло: \ufffdB\ufffd")]


async def test_after_a_failed_write_the_pass_does_not_wait_for_redis_again(
    channels: list[tuple[str, str]], told_redis: FakeRedis
) -> None:
    """Redis завис после чтения: первая запись прохода ждёт таймаута и не удаётся — остальные
    слова того же прохода Redis не ждут (каждое ждало бы ещё 5 с); дописывает следующий проход."""
    other = Alarm(code="quiet-box:y", title="Ящик y молчит", detail="ждут и его")
    feed = alarm_feed.Feed()
    await feed.tell([])  # сказанное прежним процессом прочитано: пусто
    told_redis.down = True
    await feed.tell([QUIET, other])
    tries = told_redis.writes
    told_redis.down = False
    await feed.tell([QUIET, other])

    assert tries == 1
    assert told_redis.hashes[alarm_feed.told_key()] == {
        QUIET.code: QUIET.title,
        other.code: other.title,
    }
    assert set(told_redis.hashes[alarm_feed.notes_key()]) == {QUIET.code, other.code}


# --- №52. Подтверждение собственного резерва перед HTTP -------------------------------------

GUARD_FEED = "serp-guard"
SERP = Alarm(
    code="serp-empty",
    title="Выдача пуста",
    detail="Проверка источника",
    kind=Kind("Проверки источников"),
)

type Attempt = tuple[str, str, dict[str, str | bytes]]
type BotRequests = list[tuple[httpx.Request, dict[str, str | bytes]]]


@pytest.fixture
def attempts(told_redis: FakeRedis, monkeypatch: pytest.MonkeyPatch) -> list[Attempt]:
    """Записать обращения к подставному HTTP-транспорту с успешной доставкой."""
    return _record_attempts(told_redis, monkeypatch, reject_first=False)


def _record_attempts(
    told_redis: FakeRedis, monkeypatch: pytest.MonkeyPatch, *, reject_first: bool
) -> list[Attempt]:
    """Зафиксировать резерв в момент HTTP и при необходимости отказать в первой доставке."""
    _bot(monkeypatch, CHAT)
    monkeypatch.setattr(alerts_cfg, "TELEGRAM_API", "https://bot.example.test")
    pending = alarm_feed.pending_key(GUARD_FEED)
    requests: list[Attempt] = []

    async def receive(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        held = dict(told_redis.hashes.get(pending, {}))
        requests.append((payload["chat_id"], payload["text"], held))
        if reject_first and len(requests) == 1:
            return httpx.Response(429, json={"ok": False, "description": "test refusal"})
        return httpx.Response(200, json={"ok": True, "result": {"message_id": len(requests)}})

    monkeypatch.setattr(
        alerts, "_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(receive))
    )
    return requests


def _claim_replies(monkeypatch: pytest.MonkeyPatch, fault: str) -> dict[str, str]:
    """Испортить ответ только после применения HSETNX и HGET для целевого события."""
    execute = FakePipeline.execute
    owners: dict[str, str] = {}

    def answer(pipe: FakePipeline) -> list[object]:
        reply = execute(pipe)
        if pipe.claim is None:
            return reply
        key, code, owner = pipe.claim
        if reply != [1, owner.encode()]:
            return reply
        owners[code] = owner
        if code != SERP.code:
            return reply
        if fault == "foreign":
            pipe.redis.hashes[key][code] = "other-owner"
        variants: dict[str, list[object]] = {
            "own": reply,
            "foreign": [1, b"other-owner"],
            "short": reply[:1],
            "missing": [1, None],
            "zero": [0, reply[1]],
            "boolean": [True, reply[1]],
            "extra": [*reply, 1],
        }
        return variants[fault]

    monkeypatch.setattr(FakePipeline, "execute", answer)
    return owners


@pytest.mark.parametrize("fault", ["foreign", "short", "missing", "zero", "boolean", "extra"])
async def test_serp_unconfirmed_reservation_blocks_http(
    fault: str,
    attempts: list[Attempt],
    told_redis: FakeRedis,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Даже фактически созданное поле без полного подтверждения не разрешает HTTP."""
    owners = _claim_replies(monkeypatch, fault)
    feed = Feed(GUARD_FEED)
    pending = alarm_feed.pending_key(feed.name)
    await feed.tell([SERP])

    assert set(owners) == {SERP.code}
    expected = "other-owner" if fault == "foreign" else owners[SERP.code]
    assert attempts == []
    assert feed.told == {}
    assert feed.notes == {}
    assert told_redis.hashes == {pending: {SERP.code: expected}}
    assert "резерв не подтверждён для serp-empty" in caplog.text
    await feed.tell([SERP])
    await _restarted(feed).tell([SERP])
    assert attempts == []
    assert told_redis.hashes == {pending: {SERP.code: expected}}


async def test_serp_own_reservation_precedes_one_http_attempt(
    attempts: list[Attempt], told_redis: FakeRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    owners = _claim_replies(monkeypatch, "own")
    feed = Feed(GUARD_FEED)
    pending = alarm_feed.pending_key(feed.name)
    told = alarm_feed.told_key(feed.name)
    notes = alarm_feed.notes_key(feed.name)
    await feed.tell([SERP])
    target = f"{alerts.SOURCE}: тревога: Выдача пуста. С 03:11 МСК.\nПроверка источника."
    assert set(owners) == {SERP.code}
    assert attempts == [(CHAT, target, {SERP.code: owners[SERP.code]})]
    assert pending not in told_redis.hashes
    assert told_redis.hashes[told] == {SERP.code: SERP.title}
    assert set(told_redis.hashes[notes]) == {SERP.code}
    assert not feed.unsaved
    await feed.tell([SERP])
    await _restarted(feed).tell([SERP])
    assert attempts == [(CHAT, target, {SERP.code: owners[SERP.code]})]
    assert set(told_redis.hashes) == {told, notes}


async def test_serp_unread_state_cannot_authorize_http(
    attempts: list[Attempt], told_redis: FakeRedis
) -> None:
    """Единственный отказ начального чтения исключает допуск через память процесса."""
    told_redis.fails = 1
    feed = Feed(GUARD_FEED)
    await feed.tell([SERP])
    assert not feed.recalled
    assert attempts == []
    assert feed.told == {}
    assert told_redis.hashes == {}
    assert told_redis.writes == 0


@pytest.mark.parametrize("failure", ["initial-read", "refused"])
async def test_serp_late_group_member_keeps_own_start(
    failure: str, told_redis: FakeRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    """После пропущенной доставки каждая тревога рода сохраняет минуту первого наблюдения."""
    refused = failure == "refused"
    requests = _record_attempts(told_redis, monkeypatch, reject_first=refused)
    owners = _claim_replies(monkeypatch, "own")
    feed = Feed(GUARD_FEED)
    kind = Kind("Проверки источников")
    first = replace(SERP, kind=kind)
    later = replace(QUIET, kind=kind)
    start = alarm_feed.wall_clock()
    second = start + timedelta(minutes=7)
    if not refused:
        told_redis.fails = 1
    await feed.tell([first])

    initial: list[Attempt] = []
    first_owner = owners.get(first.code)
    if refused:
        assert first_owner
        text = f"{alerts.SOURCE}: тревога: Выдача пуста. С 03:11 МСК.\nПроверка источника."
        initial.append((CHAT, text, {first.code: first_owner}))
    else:
        assert first_owner is None
    assert requests == initial
    assert told_redis.hashes == {}
    assert feed.told == {}
    assert feed.fresh == {first.code: start}

    monkeypatch.setattr(alarm_feed, "wall_clock", lambda: second)
    await feed.tell([first, later])
    assert set(owners) == {first.code, later.code}
    assert owners[first.code] != first_owner
    assert owners[first.code] != owners[later.code]
    assert feed.recalled
    assert len(requests) == len(initial) + 1
    assert requests[-1][2] == owners
    grouped = (
        f"{alerts.SOURCE}: тревога: Проверки источников — 2. С 03:11 МСК.\n"
        "• Выдача пуста\n• Ящик x молчит, с 03:18"
    )
    expected = [*initial, (CHAT, grouped, dict(owners))]
    assert requests == expected
    assert feed.notes[first.code].since == start
    assert feed.notes[later.code].since == second
    assert alarm_feed.pending_key(feed.name) not in told_redis.hashes
    assert not feed.unsaved
    restarted = _restarted(feed)
    await restarted.tell([first, later])
    assert restarted.notes == feed.notes
    assert requests == expected


@pytest.mark.parametrize("fault", ["foreign", "short"])
@pytest.mark.parametrize("phase", ["new", "cause", "gone"])
@pytest.mark.parametrize("reverse", [False, True], ids=["target-first", "neighbor-first"])
async def test_serp_unconfirmed_code_leaves_group_neighbor_independent(
    fault: str,
    phase: str,
    reverse: bool,
    attempts: list[Attempt],
    told_redis: FakeRedis,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """В одном роде A не подтверждён, B должен уйти ровно один раз со своим резервом."""
    feed = Feed(GUARD_FEED)
    kind = Kind("Проверки источников")
    a = replace(SERP, kind=kind)
    b = replace(QUIET, kind=kind)
    pair = [b, a] if reverse else [a, b]
    pending = alarm_feed.pending_key(feed.name)
    told = alarm_feed.told_key(feed.name)
    notes = alarm_feed.notes_key(feed.name)
    expected = f"{alerts.SOURCE}: {TOLD}"
    if phase == "cause":
        calm = no_cause("проверка продолжается")
        await feed.tell([replace(one, concern=calm) for one in pair])
        reason = cause("нет результатов", "проверить источник")
        pair = [replace(one, concern=reason) for one in pair]
        expected = f"{expected}\n{reason.words}"
    elif phase == "gone":
        await feed.tell(pair)
        pair = []
        expected = f"{alerts.SOURCE}: {GONE}"
    before = len(attempts)
    assert before == int(phase != "new")
    owners = _claim_replies(monkeypatch, fault)
    passes = alarm_feed.QUIET_PASSES if phase == "gone" else 1
    for _ in range(passes):
        await feed.tell(pair)

    assert set(owners) == {a.code, b.code}
    assert owners[a.code] != owners[b.code]
    retained = "other-owner" if fault == "foreign" else owners[a.code]
    during = {a.code: retained, b.code: owners[b.code]}
    assert attempts[before:] == [(CHAT, expected, during)]
    assert told_redis.hashes[pending] == {a.code: retained}
    expected_told = {b.code: b.title} if phase == "new" else {a.code: a.title}
    if phase == "cause":
        expected_told[b.code] = b.title
        assert feed.caused[a.code] is False
        assert feed.caused[b.code] is True
    assert feed.told == expected_told
    assert told_redis.hashes[told] == expected_told
    assert set(told_redis.hashes[notes]) == set(expected_told)
    assert not feed.unsaved
    await feed.tell(pair)
    assert attempts[before:] == [(CHAT, expected, during)]
    assert told_redis.hashes[pending] == {a.code: retained}


async def test_serp_foreign_reservation_is_never_overwritten(
    attempts: list[Attempt], told_redis: FakeRedis
) -> None:
    feed = Feed(GUARD_FEED)
    pending = alarm_feed.pending_key(feed.name)
    told_redis.hashes[pending] = {SERP.code: "other-owner"}
    await feed.tell([SERP])
    await feed.tell([SERP])
    assert attempts == []
    assert told_redis.hashes == {pending: {SERP.code: "other-owner"}}
    assert feed.told == {}


# --- Доказанный отказ до записи резерва ----------------------------------------------------


@pytest.fixture
def bot_requests(monkeypatch: pytest.MonkeyPatch, told_redis: FakeRedis) -> BotRequests:
    """Записать каждую попытку HTTP и состояние резервов на входе в MockTransport."""
    _bot(monkeypatch, CHAT)
    monkeypatch.setattr(alerts_cfg, "TELEGRAM_API", "https://bot.example.test")
    requests: BotRequests = []

    async def receive(request: httpx.Request) -> httpx.Response:
        pending = dict(told_redis.hashes.get(alarm_feed.pending_key(), {}))
        requests.append((request, pending))
        return httpx.Response(200, json={"ok": True, "result": {"message_id": len(requests)}})

    transport = httpx.MockTransport(receive)
    monkeypatch.setattr(alerts, "_client", lambda: httpx.AsyncClient(transport=transport))
    return requests


def _assert_refused(feed: Feed, redis: FakeRedis, requests: BotRequests) -> None:
    assert requests == []
    assert redis.hashes == {}
    assert feed.told == {}
    assert feed.notes == {}
    assert feed.uncertain == {}
    assert feed.unsaved is False


def _assert_confirmed(feed: Feed, redis: FakeRedis, requests: BotRequests) -> None:
    assert len(requests) == 1
    request, pending = requests[0]
    code, owner = redis.claims[-1]
    assert code == SERP.code
    assert owner
    assert pending == {code: owner}
    assert request.method == "POST"
    assert json.loads(request.content) == {
        "chat_id": CHAT,
        "text": f"{alerts.SOURCE}: тревога: Выдача пуста. С 03:11 МСК.\nПроверка источника.",
    }
    assert feed.uncertain == {}
    assert feed.told == {code: SERP.title}
    assert redis.hashes[alarm_feed.told_key()] == feed.told
    assert set(redis.hashes[alarm_feed.notes_key()]) == {code}
    assert alarm_feed.pending_key() not in redis.hashes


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


# --- Потеря ответа на запись резерва -------------------------------------------------------


async def _check_lost_reply(
    redis: FakeRedis,
    requests: BotRequests,
    caplog: pytest.LogCaptureFixture,
    *,
    applied: bool,
) -> None:
    feed = alarm_feed.Feed()
    caplog.set_level(logging.WARNING, logger=alarm_feed.__name__)
    redis.lose_reply[SERP.code] = applied
    await feed.tell([SERP])

    assert len(redis.claims) == 1
    code, owner = redis.claims[0]
    assert code == SERP.code
    assert owner
    assert feed.uncertain == {code: owner}
    assert "исход записи резерва неизвестен" in caplog.text
    assert owner in caplog.text
    assert requests == []
    assert feed.told == {}
    assert feed.notes == {}
    pending = {code: owner} if applied else {}
    assert redis.hashes.get(alarm_feed.pending_key(), {}) == pending
    assert alarm_feed.told_key() not in redis.hashes
    assert alarm_feed.notes_key() not in redis.hashes

    caplog.clear()
    for found in ([SERP], [], [], [SERP], [SERP]):
        await feed.tell(found)
        assert requests == []
        assert redis.claims == [(code, owner)]
        assert feed.uncertain == {code: owner}
        assert feed.told == {}
        assert feed.notes == {}
        assert redis.hashes.get(alarm_feed.pending_key(), {}) == pending
    assert "до сверки" in caplog.text
    assert owner in caplog.text
    assert redis.writes == 1
    assert alarm_feed.told_key() not in redis.hashes
    assert alarm_feed.notes_key() not in redis.hashes


async def test_serp_reserve_reply_lost_after_write(
    told_redis: FakeRedis, bot_requests: BotRequests, caplog: pytest.LogCaptureFixture
) -> None:
    """Redis применил резерв, подтверждение потеряно. Резерв остаётся до сверки."""
    await _check_lost_reply(told_redis, bot_requests, caplog, applied=True)


async def test_serp_reserve_reply_lost_without_write(
    told_redis: FakeRedis, bot_requests: BotRequests, caplog: pytest.LogCaptureFixture
) -> None:
    """Redis не применил резерв. Пустой хэш не разрешает повтор неизвестной операции."""
    await _check_lost_reply(told_redis, bot_requests, caplog, applied=False)


@pytest.mark.parametrize("applied", [True, False], ids=["written", "not-written"])
async def test_serp_lost_reserve_does_not_block_another_alarm_of_the_kind(
    told_redis: FakeRedis,
    bot_requests: BotRequests,
    *,
    applied: bool,
) -> None:
    other = replace(QUIET, kind=SERP.kind)
    feed = alarm_feed.Feed()
    told_redis.lose_reply[SERP.code] = applied
    await feed.tell([SERP, other])
    await feed.tell([other, SERP])

    assert [code for code, _ in told_redis.claims] == [SERP.code, other.code]
    uncertain = {SERP.code: told_redis.claims[0][1]}
    remaining = uncertain if applied else {}
    during = {**remaining, other.code: told_redis.claims[1][1]}
    assert len(bot_requests) == 1
    request, pending = bot_requests[0]
    assert json.loads(request.content)["text"] == f"{alerts.SOURCE}: {TOLD}"
    assert pending == during
    assert feed.uncertain == uncertain
    assert feed.told == {other.code: other.title}
    assert set(feed.notes) == {other.code}
    assert told_redis.hashes[alarm_feed.told_key()] == feed.told
    assert set(told_redis.hashes[alarm_feed.notes_key()]) == {other.code}
    assert told_redis.hashes.get(alarm_feed.pending_key(), {}) == remaining


async def test_serp_confirmed_reserve_allows_one_http_and_releases(
    told_redis: FakeRedis,
    bot_requests: BotRequests,
) -> None:
    feed = alarm_feed.Feed()
    await feed.tell([SERP])
    await feed.tell([SERP])

    assert len(told_redis.claims) == 1
    _assert_confirmed(feed, told_redis, bot_requests)


@pytest.mark.parametrize("applied", [True, False], ids=["written", "not-written"])
async def test_serp_lost_reserve_for_recovery_keeps_confirmed_alarm(
    told_redis: FakeRedis,
    bot_requests: BotRequests,
    *,
    applied: bool,
) -> None:
    feed = alarm_feed.Feed()
    await feed.tell([SERP])
    assert len(bot_requests) == 1
    notes = dict(feed.notes)
    saved = dict(told_redis.hashes[alarm_feed.notes_key()])
    told_redis.lose_reply[SERP.code] = applied
    for _ in range(alarm_feed.QUIET_PASSES + 2):
        await feed.tell([])

    assert len(told_redis.claims) == 2
    assert len(bot_requests) == 1
    assert feed.uncertain == {SERP.code: told_redis.claims[-1][1]}
    assert feed.told == {SERP.code: SERP.title}
    assert feed.notes == notes
    assert told_redis.hashes[alarm_feed.told_key()] == feed.told
    assert told_redis.hashes[alarm_feed.notes_key()] == saved
    pending = feed.uncertain if applied else {}
    assert told_redis.hashes.get(alarm_feed.pending_key(), {}) == pending


async def test_expired_preparation_retries_once_after_restart(
    told_redis: FakeRedis, bot_requests: BotRequests, monkeypatch: pytest.MonkeyPatch
) -> None:
    start = alarm_feed.wall_clock()
    deadline = start + timedelta(seconds=alarm_redis.RESERVATION_SEC)
    feed = Feed()
    pending = alarm_feed.pending_key()

    def stop_before_send(*_args: object) -> bool:
        raise asyncio.CancelledError

    with monkeypatch.context() as patch:
        patch.setattr(alarm_redis.Store, "begin_send", stop_before_send)
        with pytest.raises(asyncio.CancelledError):
            await feed.tell([SERP])
    assert bot_requests == []
    assert len(told_redis.claims) == 1
    code, original = told_redis.claims[0]
    assert code == SERP.code
    assert told_redis.hashes == {pending: {code: original}}
    assert not alarm_redis.expired(original, start)
    assert alarm_redis.expired(original, deadline)
    first, second = _restarted(feed), _restarted(feed)
    monkeypatch.setattr(alarm_feed, "wall_clock", lambda: deadline - timedelta(seconds=1))
    await first.tell([SERP])
    await second.tell([SERP])
    assert bot_requests == []
    assert told_redis.hashes == {pending: {code: original}}
    monkeypatch.setattr(alarm_feed, "wall_clock", lambda: deadline)
    await first.tell([SERP])
    await second.tell([SERP])
    await _restarted(first).tell([SERP])
    assert len(bot_requests) == 1
    assert len(told_redis.claims) == 2
    assert told_redis.claims[-1][1] != original
    assert bot_requests[0][1] == {code: told_redis.claims[-1][1]}
    assert told_redis.hashes[alarm_feed.told_key()] == {code: SERP.title}
    assert pending not in told_redis.hashes
    assert f"{pending}:sending" not in told_redis.hashes


@pytest.mark.parametrize("closing", [False, True], ids=["raised", "gone"])
async def test_unknown_delivery_requires_review_after_expiry(
    told_redis: FakeRedis,
    bot_requests: BotRequests,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    *,
    closing: bool,
) -> None:
    feed = Feed()
    start = alarm_feed.wall_clock()
    pending = alarm_feed.pending_key()
    if closing:
        await feed.tell([SERP])
        for _ in range(alarm_feed.QUIET_PASSES - 1):
            await feed.tell([])
    found = [] if closing else [SERP]
    before = len(bot_requests)
    calls: list[str] = []

    async def lose_answer(text: str) -> bool:
        calls.append(text)
        held = told_redis.hashes[pending]
        assert held == {SERP.code: told_redis.claims[-1][1]}
        assert told_redis.hashes[f"{pending}:sending"] == held
        raise asyncio.CancelledError

    monkeypatch.setattr(alarm_feed, "send_alert", lose_answer)
    with pytest.raises(asyncio.CancelledError):
        await feed.tell(found)
    assert len(calls) == 1
    assert SERP.code in feed.uncertain
    snapshot = {key: dict(values) for key, values in told_redis.hashes.items()}
    later = start + timedelta(seconds=alarm_redis.RESERVATION_SEC + 1)
    monkeypatch.setattr(alarm_feed, "wall_clock", lambda: later)
    caplog.clear()
    restarted = _restarted(feed)
    for _ in range(alarm_feed.QUIET_PASSES + 1):
        await restarted.tell(found)
        await feed.tell(found)
    assert SERP.code in restarted.uncertain
    assert "нужна сверка" in caplog.text
    assert len(calls) == 1
    assert len(bot_requests) == before
    assert told_redis.hashes == snapshot
    assert restarted.told == ({SERP.code: SERP.title} if closing else {})


def _interrupt_preparation(*_args: object) -> bool:
    """Оборвать проход после получения резерва до записи фазы отправки."""
    raise asyncio.CancelledError


async def test_escalation_preparation_resumes_once_after_restart(
    told_redis: FakeRedis, bot_requests: BotRequests, monkeypatch: pytest.MonkeyPatch
) -> None:
    feed = Feed()
    start = alarm_feed.wall_clock()
    deadline = start + timedelta(seconds=alarm_redis.RESERVATION_SEC)
    calm = replace(SERP, concern=no_cause("проверка продолжается"))
    reason = cause("нет результатов", "проверить источник")
    urgent = replace(SERP, concern=reason)
    await feed.tell([calm])
    assert len(bot_requests) == 1
    assert feed.caused[SERP.code] is False
    original_note = feed.notes[SERP.code]
    pending = alarm_feed.pending_key()
    with monkeypatch.context() as patch:
        patch.setattr(alarm_redis.Store, "begin_send", _interrupt_preparation)
        with pytest.raises(asyncio.CancelledError):
            await feed.tell([urgent])
    assert len(bot_requests) == 1
    assert len(told_redis.claims) == 2
    owner = told_redis.claims[-1][1]
    assert told_redis.hashes[pending] == {SERP.code: owner}
    assert f"{pending}:sending" not in told_redis.hashes
    assert alarm_redis.expired(owner, deadline)

    first, second = _restarted(feed), _restarted(feed)
    monkeypatch.setattr(alarm_feed, "wall_clock", lambda: deadline - timedelta(seconds=1))
    await first.tell([urgent])
    await second.tell([urgent])
    assert len(bot_requests) == 1
    assert len(told_redis.claims) == 2
    assert first.caused[SERP.code] is False
    assert told_redis.hashes[pending] == {SERP.code: owner}
    monkeypatch.setattr(alarm_feed, "wall_clock", lambda: deadline)
    await first.tell([urgent])
    await second.tell([urgent])
    await first.tell([urgent])
    await _restarted(first).tell([urgent])
    assert len(bot_requests) == 2
    assert len(told_redis.claims) == 3
    assert told_redis.claims[-1][1] != owner
    request, held = bot_requests[-1]
    assert held == {SERP.code: told_redis.claims[-1][1]}
    assert reason.words in json.loads(request.content)["text"]
    assert first.notes[SERP.code] == original_note
    assert first.caused[SERP.code] is True
    assert first.uncertain == {}
    assert pending not in told_redis.hashes
    assert f"{pending}:sending" not in told_redis.hashes
    assert told_redis.hashes[f"{alarm_feed.told_key()}:escalated"] == {SERP.code: "1"}


async def test_interrupted_escalation_requires_review_after_restart(
    told_redis: FakeRedis,
    bot_requests: BotRequests,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    feed = Feed()
    start = alarm_feed.wall_clock()
    calm = replace(SERP, concern=no_cause("проверка продолжается"))
    reason = cause("нет результатов", "проверить источник")
    urgent = replace(SERP, concern=reason)
    await feed.tell([calm])
    assert len(bot_requests) == 1
    pending = alarm_feed.pending_key()
    send = alarm_feed.send_alert

    async def lose_answer(text: str) -> bool:
        assert told_redis.hashes[f"{pending}:sending"] == told_redis.hashes[pending]
        await send(text)
        raise asyncio.CancelledError

    with monkeypatch.context() as patch:
        patch.setattr(alarm_feed, "send_alert", lose_answer)
        with pytest.raises(asyncio.CancelledError):
            await feed.tell([urgent])
    assert len(bot_requests) == 2
    assert reason.words in json.loads(bot_requests[-1][0].content)["text"]
    assert feed.uncertain == {SERP.code: "sending"}
    snapshot = {key: dict(values) for key, values in told_redis.hashes.items()}
    restarted = _restarted(feed)
    await restarted.tell([urgent])
    assert restarted.uncertain == {}
    assert told_redis.hashes == snapshot
    later = start + timedelta(seconds=alarm_redis.RESERVATION_SEC + 1)
    monkeypatch.setattr(alarm_feed, "wall_clock", lambda: later)
    caplog.clear()
    await restarted.tell([urgent])
    await restarted.tell([urgent])
    another = _restarted(restarted)
    await another.tell([urgent])
    assert restarted.uncertain == {SERP.code: "sending"}
    assert another.uncertain == restarted.uncertain
    assert "нужна сверка" in caplog.text
    assert len(bot_requests) == 2
    assert len(told_redis.claims) == 2
    assert told_redis.hashes == snapshot
    assert restarted.notes == feed.notes
    assert restarted.told == {SERP.code: SERP.title}


@pytest.mark.parametrize("closing", [False, True], ids=["ordinary", "closing"])
async def test_restart_does_not_infer_an_unreserved_escalation(
    told_redis: FakeRedis,
    bot_requests: BotRequests,
    monkeypatch: pytest.MonkeyPatch,
    *,
    closing: bool,
) -> None:
    feed = Feed()
    start = alarm_feed.wall_clock()
    urgent = replace(SERP, concern=cause("нет результатов", "проверить источник"))
    await feed.tell([urgent])
    assert len(bot_requests) == 1
    if closing:
        for _ in range(alarm_feed.QUIET_PASSES - 1):
            await feed.tell([])
        with monkeypatch.context() as patch:
            patch.setattr(alarm_redis.Store, "begin_send", _interrupt_preparation)
            with pytest.raises(asyncio.CancelledError):
                await feed.tell([])
        assert SERP.code in told_redis.hashes[alarm_feed.pending_key()]
    snapshot = {key: dict(values) for key, values in told_redis.hashes.items()}
    later = start + timedelta(seconds=alarm_redis.RESERVATION_SEC + 1)
    monkeypatch.setattr(alarm_feed, "wall_clock", lambda: later)
    restarted = _restarted(feed)
    await restarted.tell([urgent])
    await restarted.tell([urgent])
    assert restarted.caused[SERP.code] is True
    assert restarted.uncertain == {}
    assert len(bot_requests) == 1
    assert len(told_redis.claims) == 1 + int(closing)
    assert told_redis.hashes == snapshot


@pytest.mark.parametrize("replacing", [False, True], ids=["free", "expired"])
async def test_neighbor_watch_conflict_allows_fresh_claim(
    told_redis: FakeRedis,
    bot_requests: BotRequests,
    monkeypatch: pytest.MonkeyPatch,
    *,
    replacing: bool,
) -> None:
    """Сосед изменил поле между WATCH и EXEC. Та же лента должна продолжить работу."""
    feed = Feed()
    pending = alarm_feed.pending_key()
    start = alarm_feed.wall_clock()
    duration = timedelta(seconds=alarm_redis.RESERVATION_SEC)
    neighbor = alarm_redis.reservation("b" * 32, start)
    previous = alarm_redis.reservation("a" * 32, start - duration)
    if replacing:
        told_redis.hashes[pending] = {SERP.code: previous}
    execute = FakePipeline.execute

    def change_neighbor(pipe: FakePipeline) -> list[object]:
        assert pipe.claim is not None
        assert pipe.claim[1] == SERP.code
        assert pending in pipe.watched
        pipe.redis.hashes.setdefault(pending, {})[QUIET.code] = neighbor
        return execute(pipe)

    with monkeypatch.context() as patch:
        patch.setattr(FakePipeline, "execute", change_neighbor)
        await feed.tell([SERP])
    assert bot_requests == []
    assert told_redis.claims == []
    assert len(told_redis.prepared) == 1
    assert feed.uncertain == {}
    assert feed.told == {}
    assert feed.notes == {}
    assert told_redis.hashes[pending][QUIET.code] == neighbor
    assert told_redis.hashes[pending].get(SERP.code) == (previous if replacing else None)
    assert f"{pending}:sending" not in told_redis.hashes

    monkeypatch.setattr(alarm_feed, "wall_clock", lambda: start + duration)
    await feed.tell([SERP])
    await feed.tell([SERP])
    await _restarted(feed).tell([SERP])
    assert len(told_redis.prepared) == 2
    assert told_redis.prepared[0][1] != told_redis.prepared[1][1]
    assert told_redis.claims == [told_redis.prepared[1]]
    assert len(bot_requests) == 1
    assert bot_requests[0][1] == {QUIET.code: neighbor, SERP.code: told_redis.claims[0][1]}
    assert told_redis.hashes[pending] == {QUIET.code: neighbor}
    assert f"{pending}:sending" not in told_redis.hashes
    assert told_redis.hashes[alarm_feed.told_key()] == {SERP.code: SERP.title}
    assert feed.uncertain == {}


@pytest.mark.parametrize("applied", [True, False], ids=["written", "not-written"])
async def test_connection_loss_wrapped_in_watch_error_stops_retries(
    told_redis: FakeRedis,
    bot_requests: BotRequests,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    *,
    applied: bool,
) -> None:
    """Обрыв при исполнении под WATCH сохраняет неопределённость записи."""
    execute = FakePipeline.execute

    def lose_reply(pipe: FakePipeline) -> list[object]:
        try:
            return execute(pipe)
        except RedisConnectionError as exc:
            raise WatchError("Обрыв соединения под WATCH") from exc

    monkeypatch.setattr(FakePipeline, "execute", lose_reply)
    await _check_lost_reply(told_redis, bot_requests, caplog, applied=applied)


async def test_changed_owner_before_send_blocks_old_worker(
    told_redis: FakeRedis, bot_requests: BotRequests, monkeypatch: pytest.MonkeyPatch
) -> None:
    pending = alarm_feed.pending_key()
    other = alarm_redis.reservation("a" * 32, alarm_feed.wall_clock())
    execute = FakePipeline.execute

    def replace_owner(pipe: FakePipeline) -> list[object]:
        if pipe.claim is None and pending in pipe.watched:
            pipe.redis.hashes[pending][SERP.code] = other
        return execute(pipe)

    with monkeypatch.context() as patch:
        patch.setattr(FakePipeline, "execute", replace_owner)
        await Feed().tell([SERP])
    await Feed().tell([SERP])
    assert bot_requests == []
    assert told_redis.hashes == {pending: {SERP.code: other}}
    assert len(told_redis.claims) == 1


async def test_serp_stale_feed_preserves_another_workers_result(
    told_redis: FakeRedis, bot_requests: BotRequests
) -> None:
    """Два обработчика прочитали пустую ленту. Второй не повторяет уже сказанное первым."""
    first, second = Feed(), Feed()
    await first.tell([])
    await second.tell([])
    await first.tell([SERP])
    _assert_confirmed(first, told_redis, bot_requests)
    await second.tell([SERP, QUIET])

    assert len(bot_requests) == 2
    assert [code for code, _ in told_redis.claims] == [SERP.code, QUIET.code]
    assert json.loads(bot_requests[-1][0].content)["text"] == f"{alerts.SOURCE}: {TOLD}"
    assert told_redis.hashes[alarm_feed.told_key()] == {
        SERP.code: SERP.title,
        QUIET.code: QUIET.title,
    }
    assert set(told_redis.hashes[alarm_feed.notes_key()]) == {SERP.code, QUIET.code}
    assert alarm_feed.pending_key() not in told_redis.hashes


# --- две ленты в одном процессе ------------------------------------------------------------


async def test_the_two_feeds_of_the_reaper_do_not_share_what_they_said(
    channels: list[tuple[str, str]], told_redis: FakeRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Воспроизведение сессии продаж: в процессе разбора говорят лента сторожа (`reaper.FEED`)
    и лента бота продаж (`notify.BOT_FEED`). Сторож сказал X, у бота тревог нет. С общим хэшем бот
    брал X себе и через `QUIET_PASSES` проходов говорил «прошло: X», хотя X идёт, а его запись
    стирала сказанное сторожем."""
    _bot(monkeypatch, CHAT)
    watchdog, bot = _restarted(reaper.FEED), _restarted(notify.BOT_FEED)

    await watchdog.tell([QUIET])  # сторож сказал X
    for _ in range(3):
        await watchdog.tell([QUIET])  # X идёт
        await bot.tell([])  # у бота тревог нет

    assert channels == [(CHAT, TOLD)]
    assert set(told_redis.hashes) == {
        alarm_feed.told_key(watchdog.name),
        alarm_feed.notes_key(watchdog.name),
    }, "бот продаж не пишет ни сказанного, ни заметок"
    assert told_redis.hashes[alarm_feed.told_key(watchdog.name)] == {QUIET.code: QUIET.title}


def test_no_two_feeds_of_the_service_share_a_name() -> None:
    """Имя ленты — её хэш сказанного: две ленты с одним именем, в том числе две без имени,
    делили бы сказанное, как сторож и бот продаж до разделения. Ленты ищутся по коду сервиса:
    третья `Feed()` без имени краснит здесь, а не ложным «прошло» в чате эксплуатации."""
    names = [_name(call) for call in _feeds()]

    assert reaper.FEED.name in names, f"поиск не видит ленту сторожа: {names}"
    assert len(names) == len(set(names)), f"ленты с одним именем: {sorted(names)}"


def _feeds() -> Iterator[ast.Call]:
    """Вызовы `Feed(...)` в коде сервиса."""
    for path in sorted(SERVICE.rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        if "Feed(" in source:
            yield from (
                node
                for node in ast.walk(ast.parse(source))
                if isinstance(node, ast.Call) and _callee(node.func) == "Feed"
            )


def _callee(func: ast.expr) -> str | None:
    if isinstance(func, ast.Name):
        return func.id
    return func.attr if isinstance(func, ast.Attribute) else None


def _name(call: ast.Call) -> str:
    """Имя ленты, как его дал вызов: строкой — значение, выражением — его текст; без имени —
    `UNNAMED`."""
    given = [*call.args[:1], *(word.value for word in call.keywords if word.arg == "name")]
    if not given:
        return alarm_feed.UNNAMED
    return str(given[0].value) if isinstance(given[0], ast.Constant) else ast.unparse(given[0])
