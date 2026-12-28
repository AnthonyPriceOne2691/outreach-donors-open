"""Хранение состояния ленты тревог и подтверждение резервов в Redis."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Iterable, Mapping, Set
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum, auto

from redis import Redis
from redis.backoff import NoBackoff
from redis.exceptions import ExecAbortError, RedisError, WatchError
from redis.retry import Retry

from backend.config import storage

logger = logging.getLogger(__name__)
_CLAIM_REPLIES = 2


def connect(client: type[Redis], timeout: float) -> Redis:
    """Соединение на одно обращение с ограничением времени подключения и ответа."""
    return client.from_url(
        storage.REDIS_URL,
        socket_connect_timeout=timeout,
        socket_timeout=timeout,
    )


class Claim(Enum):
    """Исход попытки получить резерв до отправки уведомления."""

    CONFIRMED = auto()
    BUSY = auto()
    REFUSED = auto()
    UNKNOWN = auto()


@dataclass(frozen=True, slots=True)
class Note:
    """Начало тревоги, её род и имя для сообщения о завершении."""

    since: datetime | None = None
    kind: str = ""
    item: str = ""


@dataclass(frozen=True, slots=True)
class Changes:
    """Данные ленты и изменения, ожидающие атомарного сохранения."""

    told: Mapping[str, str]
    notes: Mapping[str, Note]
    changed: Set[str]
    release: Mapping[str, str]
    escalations: Set[str]


@dataclass(frozen=True, slots=True)
class Store:
    """Хэши одного канала одной ленты. Соединение открывается на каждую операцию."""

    connection: Callable[[], Redis]
    key: str
    noted: str
    pending: str
    escalated: str

    def claim(self, code: str, owner: str, *, known_here: bool, closing: bool) -> Claim:
        """После начала EXEC потеря ответа запрещает новую попытку до сверки."""
        executing = False
        try:
            with self.connection() as redis:
                redis.set_retry(Retry(NoBackoff(), 0))
                if redis.hget(self.pending, code) is not None:
                    return Claim.BUSY
                with redis.pipeline() as pipe:
                    pipe.watch(self.key, self.escalated)
                    known = pipe.hget(self.key, code)
                    if (known is not None) != known_here:
                        return Claim.BUSY
                    if (
                        not closing
                        and known is not None
                        and pipe.hget(self.escalated, code) is not None
                    ):
                        return Claim.BUSY
                    pipe.multi()
                    pipe.hsetnx(self.pending, code, owner)
                    pipe.hget(self.pending, code)
                    executing = True
                    reply = pipe.execute()
        except ExecAbortError as exc:
            logger.warning("лента тревог: резерв Redis, отмена EXEC (%s)", type(exc).__name__)
            return Claim.REFUSED
        except RedisError as exc:
            step = "EXEC" if executing else "подготовка"
            logger.warning("лента тревог: резерв Redis, %s (%s)", step, type(exc).__name__)
            return Claim.UNKNOWN if executing else Claim.REFUSED
        return _claim_result(reply, owner)

    def read(self) -> tuple[dict[str, str], dict[str, Note]] | None:
        """Прочитать сказанное и заметки. При отказе лента повторит чтение позже."""
        try:
            with self.connection() as redis:
                raw, noted = redis.hgetall(self.key), redis.hgetall(self.noted)
        except RedisError as exc:
            logger.warning(
                "лента тревог: сказанное из Redis не прочитано (%s), повтор следующим проходом",
                type(exc).__name__,
            )
            return None
        told = {_text(code): _text(title) for code, title in _pairs(raw)}
        notes = {_text(code): _note(value) for code, value in _pairs(noted)}
        return told, {code: note for code, note in notes.items() if code in told}

    def write(self, changes: Changes, *, bot_set: bool) -> bool | None:
        """При конфликте WATCH повторить сверку. При сбое Redis остановить запись до прохода."""
        for _ in range(2):
            try:
                return self._store_changes(changes, bot_set=bot_set)
            except WatchError as exc:
                logger.warning(
                    "лента тревог: конфликт записи результата уведомления (%s)",
                    type(exc).__name__,
                )
            except RedisError as exc:
                logger.warning(
                    "лента тревог: сказанное в Redis не записано (%s), повтор следующим проходом",
                    type(exc).__name__,
                )
                return None
        return False

    def _store_changes(self, changes: Changes, *, bot_set: bool) -> bool:
        """Изменить поля и снять собственные резервы одной транзакцией."""
        with self.connection() as redis, redis.pipeline() as pipe:
            held: dict[str, str] = {}
            if bot_set or changes.release:
                pipe.watch(self.pending)
                raw = pipe.hgetall(self.pending)
                if not isinstance(raw, dict):
                    logger.warning("лента тревог: не удалось сверить владельцев резервов")
                    return False
                held = {_text(k): _text(v) for k, v in _pairs(raw)}
                pipe.multi()
            owned = {code for code, owner in changes.release.items() if held.get(code) == owner}
            if changes.release.keys() - owned:
                logger.warning("лента тревог: сменился владелец резерва")
            changed = {
                code for code in changes.changed if held.get(code) == changes.release.get(code)
            }
            titles = {code: changes.told[code] for code in changed if code in changes.told}
            notes = {
                code: _dumped(changes.notes[code])
                for code in titles
                if changes.notes[code] != Note()
            }
            if titles:
                pipe.hset(self.key, mapping=titles)
            if notes:
                pipe.hset(self.noted, mapping=notes)
            if escalated := changes.escalations & titles.keys():
                pipe.hset(self.escalated, mapping=dict.fromkeys(escalated, "1"))
            if gone := changed - titles.keys():
                pipe.hdel(self.key, *gone)
                pipe.hdel(self.escalated, *gone)
            if unnoted := changed - notes.keys():
                pipe.hdel(self.noted, *unnoted)
            if owned:
                pipe.hdel(self.pending, *owned)
            pipe.execute()
        return True


def _claim_result(reply: object, owner: str) -> Claim:
    """Подтверждение требует захвата и совпадения владельца в одной транзакции."""
    if not isinstance(reply, list) or len(reply) != _CLAIM_REPLIES:
        return Claim.UNKNOWN
    added, stored = reply
    if isinstance(added, bool) or not isinstance(added, int):
        return Claim.UNKNOWN
    if not isinstance(stored, (str, bytes)):
        return Claim.UNKNOWN
    if added == 1 and _text(stored) == owner:
        return Claim.CONFIRMED
    if added == 0 and _text(stored) != owner:
        return Claim.BUSY
    return Claim.UNKNOWN


def _pairs(raw: object) -> Iterable[tuple[object, object]]:
    """Из ответа неожиданной формы нельзя извлечь пары."""
    return raw.items() if isinstance(raw, dict) else ()


def _dumped(note: Note) -> str:
    since = None if note.since is None else note.since.isoformat()
    return json.dumps({"since": since, "kind": note.kind, "item": note.item}, ensure_ascii=False)


def _note(raw: object) -> Note:
    """При повреждении заметки сохранить возможность сообщить о завершении тревоги."""
    try:
        found = json.loads(_text(raw))
        return Note(
            _moment(found.get("since")), str(found.get("kind") or ""), str(found.get("item") or "")
        )
    except (ValueError, TypeError, AttributeError) as exc:
        logger.warning(
            "лента тревог: заметка о сказанной тревоге не разобрана (%s) — «прошло» без времени",
            type(exc).__name__,
        )
        return Note()


def _moment(raw: object) -> datetime | None:
    if not raw:
        return None
    moment = datetime.fromisoformat(str(raw))
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)


def _text(raw: object) -> str:
    return raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
