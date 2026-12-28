"""Хранение состояния ленты тревог и подтверждение резервов в Redis."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable, Iterable, Mapping, Set
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum, auto

from redis import Redis
from redis.backoff import NoBackoff
from redis.client import Pipeline
from redis.exceptions import ExecAbortError, RedisError, WatchError
from redis.retry import Retry

from backend.config import storage

logger = logging.getLogger(__name__)
_CLAIM_REPLIES = 2
RESERVATION_SEC = 120
_RESERVED = re.compile(r"reserved:([0-9]{1,16}):[0-9a-f]{32}(?P<escalation>:escalation)?")


def reservation(owner: str, now: datetime, *, escalation: bool = False) -> str:
    """Срок подготовки в UTC, владелец и признак появления повода."""
    deadline = int(now.timestamp() * 1000) + RESERVATION_SEC * 1000
    suffix = ":escalation" if escalation else ""
    return f"reserved:{deadline}:{owner}{suffix}"


def expired(raw: object, now: datetime) -> bool:
    """Старые и повреждённые записи не дают права на повтор."""
    match = _RESERVED.fullmatch(_text(raw))
    return match is not None and int(match[1]) <= int(now.timestamp() * 1000)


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
    REVIEW = auto()


def _reservation_state(held: object, sending: object, now: datetime) -> Claim | None:
    """Разрешить захват свободного кода или замену истёкшей подготовки."""
    if sending is not None:
        if held is None or sending != held or expired(sending, now):
            return Claim.REVIEW
        return Claim.BUSY
    if held is not None and not expired(held, now):
        return Claim.BUSY
    return None


def _claim_failure(exc: RedisError, *, executing: bool) -> tuple[Claim, str]:
    """Определить исход и подготовить предупреждение без содержимого исключения."""
    error = type(exc).__name__
    if isinstance(exc, ExecAbortError):
        return Claim.REFUSED, f"резерв Redis, отмена EXEC ({error})"
    # Клиент Redis может обернуть обрыв соединения под WATCH в WatchError.
    if isinstance(exc, WatchError) and exc.__cause__ is None and exc.__context__ is None:
        return Claim.REFUSED, "конфликт WATCH при захвате резерва"
    step = "EXEC" if executing else "подготовка"
    result = Claim.UNKNOWN if executing else Claim.REFUSED
    return result, f"резерв Redis, {step} ({error})"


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

    def writable(
        self, held: Mapping[str, str], sending: Mapping[str, str]
    ) -> tuple[set[str], set[str]]:
        """Снять можно только свой резерв с совпадающим владельцем в обеих фазах."""
        owned = {
            code
            for code, owner in self.release.items()
            if held.get(code) == owner and sending.get(code) == owner
        }
        if self.release.keys() - owned:
            logger.warning("лента тревог: сменился владелец резерва")
        changed = {
            code
            for code in self.changed
            if code in owned
            or (code not in self.release and code not in held and code not in sending)
        }
        return changed, owned


@dataclass(frozen=True, slots=True)
class Store:
    """Хэши одного канала одной ленты. Соединение открывается на каждую операцию."""

    connection: Callable[[], Redis]
    key: str
    noted: str
    pending: str
    escalated: str

    @property
    def sending(self) -> str:
        """После перехода в эту фазу истечение срока требует сверки."""
        return f"{self.pending}:sending"

    def _can_claim(self, pipe: Pipeline, code: str, *, known_here: bool, closing: bool) -> bool:
        """Под WATCH сверить состояние тревоги и уже подтверждённое повышение."""
        known = pipe.hget(self.key, code)
        if (known is not None) != known_here:
            return False
        return closing or known is None or pipe.hget(self.escalated, code) is None

    def claim(
        self, code: str, owner: str, *, known_here: bool, closing: bool, now: datetime
    ) -> Claim:
        """Заменяем только просроченную подготовку под наблюдением за обеими фазами."""
        executing = False
        try:
            with self.connection() as redis:
                redis.set_retry(Retry(NoBackoff(), 0))
                with redis.pipeline() as pipe:
                    pipe.watch(self.key, self.escalated, self.pending, self.sending)
                    held = pipe.hget(self.pending, code)
                    sending = pipe.hget(self.sending, code)
                    blocked = _reservation_state(held, sending, now)
                    if blocked is not None:
                        return blocked
                    if not self._can_claim(pipe, code, known_here=known_here, closing=closing):
                        return Claim.BUSY
                    pipe.multi()
                    if held is not None:
                        pipe.hdel(self.pending, code)
                    pipe.hsetnx(self.pending, code, owner)
                    pipe.hget(self.pending, code)
                    executing = True
                    reply = pipe.execute()
                    if held is not None:
                        if not isinstance(reply, list) or reply[:1] != [1]:
                            return Claim.UNKNOWN
                        reply = reply[1:]
        except RedisError as exc:
            result, message = _claim_failure(exc, executing=executing)
            logger.warning("лента тревог: %s", message)
            return result
        return _claim_result(reply, owner)

    def begin_send(self, owners: Mapping[str, str], now: datetime) -> bool:
        """Зафиксировать начало отправки всей группы до обращения к транспорту."""
        if not owners or any(expired(owner, now) for owner in owners.values()):
            return False
        try:
            with self.connection() as redis:
                redis.set_retry(Retry(NoBackoff(), 0))
                with redis.pipeline() as pipe:
                    pipe.watch(self.pending, self.sending)
                    for code, owner in owners.items():
                        if _text(pipe.hget(self.pending, code)) != owner:
                            return False
                        if pipe.hget(self.sending, code) is not None:
                            return False
                    pipe.multi()
                    pipe.hset(self.sending, mapping=dict(owners))
                    for code in owners:
                        pipe.hget(self.sending, code)
                    reply = pipe.execute()
        except RedisError as exc:
            logger.warning(
                "лента тревог: начало отправки не подтверждено (%s)",
                type(exc).__name__,
            )
            return False
        return _send_confirmed(reply, owners)

    def read(
        self,
        *,
        bot_set: bool,
    ) -> tuple[dict[str, str], dict[str, Note], set[str]] | None:
        """Восстановить сказанное, заметки и незавершённые повышения тревог."""
        try:
            with self.connection() as redis:
                raw, noted = redis.hgetall(self.key), redis.hgetall(self.noted)
                pending = redis.hgetall(self.pending) if bot_set else {}
                sending = redis.hgetall(self.sending) if bot_set else {}
        except RedisError as exc:
            logger.warning(
                "лента тревог: сказанное из Redis не прочитано (%s), повтор следующим проходом",
                type(exc).__name__,
            )
            return None
        told = {_text(code): _text(title) for code, title in _pairs(raw)}
        notes = {_text(code): _note(value) for code, value in _pairs(noted)}
        unfinished = {
            _text(code)
            for entries in (pending, sending)
            for code, owner in _pairs(entries)
            if (match := _RESERVED.fullmatch(_text(owner))) and match["escalation"]
        }
        remembered = {code: note for code, note in notes.items() if code in told}
        return told, remembered, unfinished & told.keys()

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
            sending: dict[str, str] = {}
            if bot_set or changes.release:
                pipe.watch(self.pending, self.sending)
                raw = pipe.hgetall(self.pending)
                active = pipe.hgetall(self.sending)
                if not isinstance(raw, dict) or not isinstance(active, dict):
                    logger.warning("лента тревог: не удалось сверить владельцев резервов")
                    return False
                held = {_text(k): _text(v) for k, v in _pairs(raw)}
                sending = {_text(k): _text(v) for k, v in _pairs(active)}
                pipe.multi()
            changed, owned = changes.writable(held, sending)
            self._queue_changes(pipe, changes, changed)
            if owned:
                pipe.hdel(self.pending, *owned)
                pipe.hdel(self.sending, *owned)
            pipe.execute()
        return True

    def _queue_changes(self, pipe: Pipeline, changes: Changes, changed: set[str]) -> None:
        """Поставить запись состояния в ту же транзакцию, что и снятие резервов."""
        titles = {code: changes.told[code] for code in changed if code in changes.told}
        by_code = changes.notes
        notes = {code: _dumped(by_code[code]) for code in titles if by_code[code] != Note()}
        if titles:
            pipe.hset(self.key, mapping=dict(titles.items()))
        if notes:
            pipe.hset(self.noted, mapping=dict(notes.items()))
        if escalated := changes.escalations & titles.keys():
            pipe.hset(self.escalated, mapping=dict.fromkeys(escalated, "1"))
        if gone := changed - titles.keys():
            pipe.hdel(self.key, *gone)
            pipe.hdel(self.escalated, *gone)
        if unnoted := changed - notes.keys():
            pipe.hdel(self.noted, *unnoted)


def _send_confirmed(reply: object, owners: Mapping[str, str]) -> bool:
    """Проверить все ответы чтения владельцев после записи фазы отправки."""
    if not isinstance(reply, list) or len(reply) != len(owners) + 1:
        return False
    return all(
        isinstance(value, (str, bytes)) and _text(value) == owner
        for value, owner in zip(reply[1:], owners.values(), strict=True)
    )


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
