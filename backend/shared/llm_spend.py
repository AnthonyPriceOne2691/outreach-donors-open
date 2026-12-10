"""Резерв расхода на вызов модели — до вызова, с расчётом после (слово владельца 28.11.2026).

Токены считаются только по телу удачного ответа (`llm.tokens_of`), и до этого модуля вызов без
такого тела не оставлял в расходе ничего: ответ потерян после отправки (таймаут чтения, обрыв),
провайдер ответил 5xx посреди работы, процесс упал посреди вызова. Провайдер мог взять за них
деньги, а дневные потолки модели (`core/llm_caps.py`) видели меньше, чем потрачено.

Теперь каждый вызов, как авторизация платежа:

- **резерв** — до HTTP-вызова строка худшего случая (`llm.worst_tokens`) своей короткой
  транзакцией: падение вызывающего её не откатит, и потолки видят вызов «в пути»;
- **расчёт** — ответ пришёл: резерв становится счётом (`fact`) — токены ответа (`llm.tokens_of`),
  прогон и этап области вызова (`scope`), своей фиксацией в самом вызове (30.11.2026): падение
  вызывающего счёт больше не откатит, и вызывающий его не пишет. Отказ заведомо бесплатен
  (`llm_refusal.paid`) — резерв снимается (`release`); иначе остаётся оценкой (`keep`);
- **сторож** — резерв, не закрытый к сроку (процесс упал посреди вызова, расчёт не записался),
  переводит в оценку разбор мёртвых (`core/usage_holds.expire`, `workers/reaper.py`).

Записывает ядро расхода (`core/usage.py`): общий слой ядра не знает, поэтому ядро подключается
само, когда процесс его импортирует (`attach`), — модель зовут только те, кто пишет расход.
**Нет учёта — нет вызова:** не подключено или резерв не записан — вызов не делается, и вызывающий
получает отказ словами (`Ticket.why`), а не трату мимо потолка. Сбой расчёта после вызова — строка
журнала: резерв остаётся, сторож переведёт его в оценку — ошибка в безопасную сторону.

**Строгий потолок** (30.11.2026): учёт пишет резерв, только если худший случай вызова помещается в
потолок вместе с уже потраченным (`core/usage_holds.py`); нет — отказ правила (`RefusedError`, у ядра —
`LlmCapExceededError`) идёт вызывающему как есть, а не отказом учёта: его ловят те же места, что
ловят отказ предварительной проверки потолка.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Protocol

logger = logging.getLogger(__name__)

#: Почему вызова не будет — словами отказа (`Ticket.why`).
NO_LEDGER = "учёт расхода модели не подключён — вызов не сделан"
NOT_RESERVED = "резерв расхода модели не записан ({why}) — вызов не сделан"


class RefusedError(RuntimeError):
    """Учёт не пустил вызов по правилу — потолок расхода (у ядра `usage.LlmCapExceededError`):
    вызова нет, и отказ идёт вызывающему как есть, а не отказом учёта (`NOT_RESERVED`)."""


@dataclass(frozen=True, slots=True)
class Scope:
    """Чей вызов: прогон и этап траты (`Stage` ядра значением) — их пишет счёт вызова. Пусто —
    без прогона, этап — по операции (`core/usage.OPERATION_STAGES`)."""

    run_id: int | None = None
    stage: str | None = None


_scope: ContextVar[Scope] = ContextVar("llm_spend_scope", default=Scope())  # noqa: B039 — неизменяемый


@contextmanager
def scope(*, run_id: int | None = None, stage: str | None = None) -> Iterator[Scope]:
    """Область вызовов модели прогона или этапа: счёт и резерв каждого вызова внутри несут их.
    Вложенная область наследует, что не назвала сама; задачи `asyncio`, начатые внутри, — тоже
    (контекст копируется при создании задачи)."""
    outer = _scope.get()
    inner = Scope(
        outer.run_id if run_id is None else run_id, outer.stage if stage is None else stage
    )
    token = _scope.set(inner)
    try:
        yield inner
    finally:
        _scope.reset(token)


def current() -> Scope:
    """Область вызова сейчас (`scope`)."""
    return _scope.get()


@dataclass(frozen=True, slots=True)
class Hold:
    """Резерв одного вызова: метка вызова (`X-Client-Request-Id`), модель, операция расхода,
    оценка худшего случая в токенах, тема журнала, срок, после которого незакрытый резерв —
    оценка (секунд от записи), и область вызова (`scope`): прогон и этап."""

    call_id: str
    model: str
    operation: str
    tokens: int
    topic: str
    deadline_sec: float
    run_id: int | None = None
    stage: str | None = None


@dataclass(frozen=True, slots=True)
class Ticket:
    """Резерв записан (`hold_id`) — или почему вызова не будет (`why`, `permanent`)."""

    hold_id: int | None
    why: str = ""
    permanent: bool = False


class Ledger(Protocol):
    """Учёт резервов: ядро расхода (`core/usage_holds.LEDGER`), тест — свой, в памяти."""

    async def reserve(self, hold: Hold) -> int: ...

    async def fact(self, hold_id: int, tokens: int) -> None: ...

    async def release(self, hold_id: int) -> None: ...

    async def keep(self, hold_id: int) -> None: ...


#: Чей учёт: один на процесс (`attach`).
_ledger: list[Ledger] = []


def attach(ledger: Ledger) -> None:
    """Подключить учёт резервов: ядро расхода при импорте, тест — свой."""
    _ledger[:] = [ledger]


def detach() -> None:
    """Отключить учёт — для тестов: память процесса живёт дольше теста."""
    _ledger.clear()


def attached() -> bool:
    """Подключён ли учёт резервов."""
    return bool(_ledger)


async def reserve(hold: Hold) -> Ticket:
    """Записать резерв до вызова. Не подключено или не записалось — `Ticket` без резерва,
    и вызова не будет: трата мимо учёта хуже несделанного вызова. Отказ потолка (`RefusedError`) —
    исключением вызывающему: это решение правила, а не сбой учёта."""
    where = {"call_id": hold.call_id, "operation": hold.operation, "tokens": hold.tokens}
    if not _ledger:
        logger.error("%s: %s", hold.topic, NO_LEDGER, extra=where)
        return Ticket(None, NO_LEDGER, permanent=True)
    try:
        return Ticket(await _ledger[0].reserve(hold))
    except RefusedError:
        raise
    except Exception as exc:  # любой сбой учёта: вызова не будет, причина — словами отказа
        logger.exception("%s: резерв расхода модели не записан", hold.topic, extra=where)
        return Ticket(None, NOT_RESERVED.format(why=type(exc).__name__))


async def fact(ticket: Ticket, tokens: int) -> None:
    """Ответ пришёл: резерв — счётом вызова, токены ответа (`llm.tokens_of`)."""
    await _settle(ticket, "fact", tokens)


async def release(ticket: Ticket) -> None:
    """Снять резерв: отказ заведомо бесплатен."""
    await _settle(ticket, "release")


async def keep(ticket: Ticket) -> None:
    """Оставить резерв оценкой: провайдер мог взять деньги, а счёта нет."""
    await _settle(ticket, "keep")


async def _settle(ticket: Ticket, how: str, tokens: int = 0) -> None:
    """Расчёт после вызова. Не записался — строка журнала: резерв остался, и сторож переведёт его
    в оценку (`core/usage_holds.expire`) — ошибка в безопасную сторону, а не трата мимо потолка."""
    if ticket.hold_id is None or not _ledger:
        return
    ledger = _ledger[0]
    try:
        if how == "fact":
            await ledger.fact(ticket.hold_id, tokens)
        elif how == "keep":
            await ledger.keep(ticket.hold_id)
        else:
            await ledger.release(ticket.hold_id)
    except Exception:  # вызов модели уже кончился: резерв остался, его закроет сторож
        logger.exception(
            "резерв расхода модели №%s не закрыт (%s) — сторож переведёт его в оценку",
            ticket.hold_id,
            how,
            extra={"tokens": tokens},
        )
