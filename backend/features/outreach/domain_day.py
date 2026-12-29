"""Один проход по доменам за календарный день Москвы.

Отметка старта общая для всех процессов. До подтверждения захвата проверка запрещена.
После обрыва остаётся незавершённый проход, после ошибки — её вид. Повтора в тот же
день нет. Сохранность отметок при перезапуске обеспечивает общее хранилище Redis.

Проверяющая функция получает полный список и возвращает имена из проверяемого списка
блокировок. Источник передаёт вызывающий код. Контрольные письма не нужны.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections import Counter
from collections.abc import Awaitable, Callable, Collection, Iterable
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, Literal, Protocol
from uuid import uuid4
from zoneinfo import ZoneInfo

from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from backend.features.letters.delivery_trouble import reason_of
from backend.features.outreach import domain_set
from backend.shared.queue import RESULT_TTL

if TYPE_CHECKING:
    from backend.features.letters.events import DeliveryEvent

MOSCOW = ZoneInfo("Europe/Moscow")
DAY_PREFIX = "outreach:domain-day:"
EVENT_PREFIX = "outreach:domain-event:"
Check = Callable[[tuple[str, ...]], Awaitable[Collection[str] | None]]


class Store(Protocol):
    """Используемая часть синхронного клиента Redis."""

    def set(self, key: str, value: str, /, *, nx: bool, ex: int | None) -> object: ...
    def get(self, key: str, /) -> object: ...


class DayError(RuntimeError):
    """Проверку нельзя считать выполненной."""


class Report(BaseModel, frozen=True):
    """Пустой список попаданий возможен только у завершённой проверки."""

    day: date
    state: Literal["started", "done", "failed"]
    domains: tuple[str, ...] = ()
    listed: tuple[str, ...] | None = None
    error: str | None = None
    repeated: bool = False


def moscow_day(moment: datetime) -> date:
    if moment.utcoffset() is None:
        raise ValueError("Для проверки доменов нужно время с часовым поясом")
    return moment.astimezone(MOSCOW).date()


def _read(store: Store, key: str) -> str | None:
    raw = store.get(key)
    if isinstance(raw, bytes):
        return raw.decode()
    if raw is None or isinstance(raw, str):
        return raw
    raise DayError("Не удалось прочитать отметку проверки доменов")


def _insert(store: Store, key: str, value: str, ttl: int | None) -> bool:
    written = store.set(key, value, nx=True, ex=ttl)
    if written is True:
        return True
    if written is None:
        return False
    raise DayError("Хранилище не подтвердило запись отметки")


def _reserve(store: Store, day: date) -> str | Report:
    """Только победитель SET NX получает ключ для записи своего результата."""
    key = f"{DAY_PREFIX}{day.isoformat()}"
    token = uuid4().hex
    won = _insert(store, key, token, RESULT_TTL)
    owner = _read(store, key)
    if not owner or (won and owner != token):
        raise DayError("Не подтверждён владелец проверки доменов за день")
    result_key = f"{key}:result:{owner}"
    if won:
        return result_key
    raw = _read(store, result_key)
    if raw is None:
        return Report(day=day, state="started", repeated=True)
    report = Report.model_validate_json(raw)
    if report.day != day or (report.state == "done" and report.listed is None):
        raise DayError("Повреждён результат проверки доменов за день")
    return report.model_copy(update={"repeated": True})


def _finish(store: Store, key: str, report: Report) -> None:
    payload = report.model_dump_json()
    if not _insert(store, key, payload, RESULT_TTL) and _read(store, key) != payload:
        raise DayError("Не удалось подтвердить итог проверки доменов")


async def run_once(
    session: AsyncSession, check: Check, *, redis: Store, now: datetime | None = None
) -> Report:
    """Захватить московский день до чтения доменов и проверки.

    При повторе вернуть сохранённое состояние. Ошибка источника остаётся видимой
    вызывающему коду и следующему процессу. Отмена оставляет отметку старта.
    Транзакцией сессии управляет вызывающий код.
    """
    day = moscow_day(now or datetime.now(UTC))
    reserved = await asyncio.to_thread(_reserve, redis, day)
    if isinstance(reserved, Report):
        return reserved
    domains: tuple[str, ...] = ()
    try:
        domains = tuple(await domain_set.collect(session))
        found = await check(domains) if domains else ()
        if found is None or isinstance(found, str):
            raise DayError("Источник не вернул список доменов")
        names = {domain_set.normalize(name) for name in found}
        listed = tuple(domain for domain in domains if domain in names)
    except Exception as exc:
        failed = Report(day=day, state="failed", domains=domains, error=type(exc).__name__)
        await asyncio.to_thread(_finish, redis, reserved, failed)
        raise
    report = Report(day=day, state="done", domains=domains, listed=listed)
    await asyncio.to_thread(_finish, redis, reserved, report)
    return report


def _kind(event: DeliveryEvent) -> str | None:
    if event.kind == "spamreport":
        return "complaint"
    if event.kind == "bounce" and event.soft:
        return "blocked"
    if event.kind in {"deferred", "blocked", "bounce", "dropped"}:
        return event.kind
    return None


def record_events(redis: Store, domain: str, events: Iterable[DeliveryEvent]) -> Counter[str]:
    """Сохранить отказы уже сопоставленных писем и вернуть число новых событий по видам.

    Номер платформы общий для всех доменов, видов и дней. Одна атомарная запись хранит
    и признак учёта, и результат. Номер без срока давности хранится в виде отпечатка.
    Без номера каждое событие самостоятельно, как в журнале здоровья ящика.
    В запись не попадают адрес получателя, ответ сервера и текст письма.
    """
    host = domain_set.normalize(domain)
    if not host:
        raise ValueError("Для учёта отказов нужен домен отправителя")
    counts: Counter[str] = Counter()
    for event in events:
        kind = _kind(event)
        if kind is None:
            continue
        number = (event.event_id or "").strip()
        identity = hashlib.sha256(number.encode()).hexdigest() if number else uuid4().hex
        reason = reason_of(event.reason, status=event.status).kind.value
        payload = json.dumps({"domain": host, "kind": kind, "reason": reason})
        if _insert(redis, f"{EVENT_PREFIX}{identity}", payload, None):
            counts[kind] += 1
    return counts
