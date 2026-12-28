"""Общие подделки Redis для тестов ленты тревог и почтового сторожа."""

from __future__ import annotations

from collections.abc import Callable

from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import ExecAbortError, WatchError
from redis.retry import Retry


class FakeRedis:
    """Redis сказанного: хэши в памяти теста — переживают «перезапуск» (новый `Feed()`);
    значение байтами отдаётся как есть; `down` — Redis не отвечает ни на чтение, ни на запись;
    `fails` — не ответит на столько ближайших обращений; `writes` — сколько было попыток записи."""

    def __init__(self) -> None:
        self.hashes: dict[str, dict[str, str | bytes]] = {}
        self.down = False
        self.fails = 0
        self.writes = 0
        self.prepared: list[tuple[str, str]] = []
        self.claims: list[tuple[str, str]] = []
        self.refuse: set[str] = set()
        self.abort: set[str] = set()
        self.lose_reply: dict[str, bool] = {}
        self.retry: Retry | None = None

    def set_retry(self, retry: Retry) -> None:
        self.retry = retry

    def hget(self, key: str, code: str) -> bytes | None:
        self.answer()
        value = self.hashes.get(key, {}).get(code)
        return None if value is None else _raw(value)

    def __enter__(self) -> FakeRedis:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def hgetall(self, key: str) -> dict[bytes, bytes]:
        self.answer()
        return {_raw(code): _raw(title) for code, title in self.hashes.get(key, {}).items()}

    def pipeline(self) -> FakePipeline:
        return FakePipeline(self)

    def answer(self) -> None:
        if self.down or self.fails > 0:
            self.fails = max(self.fails - 1, 0)
            raise RedisConnectionError("выдуманный Redis не отвечает")


class FakePipeline:
    """Транзакция Redis: команды копятся и применяются вместе на `execute`."""

    def __init__(self, redis: FakeRedis) -> None:
        self.redis = redis
        self.commands: list[Callable[[], object]] = []
        self.claim: tuple[str, str, str] | None = None
        self.watched: dict[str, dict[str, str | bytes]] = {}
        self.in_multi = False

    def watch(self, *keys: str) -> None:
        self.redis.answer()
        self.watched = {key: dict(self.redis.hashes.get(key, {})) for key in keys}

    def multi(self) -> None:
        self.in_multi = True

    def hgetall(self, key: str) -> dict[bytes, bytes]:
        assert self.watched
        assert not self.in_multi
        return self.redis.hgetall(key)

    def hget(self, key: str, code: str) -> bytes | None:
        if self.watched and not self.in_multi:
            return self.redis.hget(key, code)
        self.commands.append(lambda: self.redis.hget(key, code))
        return None

    def hsetnx(self, key: str, code: str, owner: str) -> None:
        self.claim = key, code, owner
        self.redis.prepared.append((code, owner))
        if code in self.redis.refuse:
            self.redis.refuse.remove(code)
            raise RedisConnectionError("отказ до исполнения транзакции")

        def insert() -> int:
            values = self.redis.hashes.setdefault(key, {})
            if code in values:
                return 0
            values[code] = owner
            return 1

        self.commands.append(insert)

    def hdel(self, key: str, *codes: str) -> None:
        def remove() -> int:
            values = self.redis.hashes.get(key, {})
            count = len(values)
            for code in codes:
                values.pop(code, None)
            if not values:
                self.redis.hashes.pop(key, None)
            return count - len(values)

        self.commands.append(remove)

    def __enter__(self) -> FakePipeline:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def delete(self, key: str) -> None:
        self.commands.append(lambda: self.redis.hashes.pop(key, None))

    def hset(self, key: str, *, mapping: dict[str, str]) -> None:
        self.commands.append(lambda: self.redis.hashes.setdefault(key, {}).update(mapping))

    def execute(self) -> list[object]:
        self.redis.writes += 1
        self.redis.answer()
        if any(self.redis.hashes.get(key, {}) != value for key, value in self.watched.items()):
            raise WatchError("изменение под WATCH")
        lost = None
        if self.claim is not None:
            _, code, owner = self.claim
            self.redis.claims.append((code, owner))
            if code in self.redis.abort:
                self.redis.abort.remove(code)
                raise ExecAbortError("транзакция отменена до исполнения")
            lost = self.redis.lose_reply.pop(code, None)
        if lost is False:
            raise RedisConnectionError("ответ потерян без записи")
        result = [command() for command in self.commands]
        if lost is True:
            raise RedisConnectionError("ответ потерян после записи")
        return result


def _raw(value: str | bytes) -> bytes:
    return value if isinstance(value, bytes) else value.encode()


def test_reservations_are_isolated_and_keep_the_first_owner() -> None:
    """Занятый резерв сохраняет владельца, другой экземпляр начинает с пустого хэша."""
    first, second = FakeRedis(), FakeRedis()
    with first.pipeline() as pipe:
        pipe.watch("pending")
        pipe.multi()
        pipe.hsetnx("pending", "alarm", "first")
        pipe.hget("pending", "alarm")
        assert first.hget("pending", "alarm") is None
        assert pipe.execute() == [1, b"first"]

    with first.pipeline() as pipe:
        pipe.watch("pending")
        pipe.multi()
        pipe.hsetnx("pending", "alarm", "other")
        pipe.hget("pending", "alarm")
        assert pipe.execute() == [0, b"first"]

    assert first.hget("pending", "alarm") == b"first"
    assert first.claims == [("alarm", "first"), ("alarm", "other")]
    assert second.hgetall("pending") == {}
    assert second.claims == []
    assert second.writes == 0
