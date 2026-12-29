"""Разовая нормализация записей судьи рекламодателей.

Без ключа выводятся три числа в порядке всего, исправимых, неоднозначных.
С полным --apply второе число означает количество исправленных строк.
Проверка под замком и запись в журнал принадлежат одной транзакции.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
import threading
from dataclasses import dataclass, field

from sqlalchemy import event, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from backend.cli.prune import in_session
from backend.features.access.repository import AccessRepository
from backend.features.core.domain import AuditAction, Stage
from backend.features.crawl import judge_facts
from backend.features.crawl.judge_normalize import classify_facts

TOTAL_SECONDS = 60
LOCK_SECONDS = 5
HOLD_SECONDS = 10
AUDIT_TARGET = "advertisers:judge-normalize"
EXIT_REFUSED = 1
EXIT_FAILED = 2
EXIT_HOLD_TIMEOUT = 7


@dataclass(slots=True)
class _Plan:
    total: int = 0
    missing: set[int] = field(default_factory=set)
    ambiguous: int = 0


class _RefusedError(ValueError):
    """Безопасное сообщение об отказе без значений из базы."""


class _HoldTimeoutError(TimeoutError):
    """Истёк срок работы после получения блокировки таблицы."""


class _CommitTimeoutError(TimeoutError):
    """Срок истёк, когда результат фиксации уже нельзя считать откатом."""


class _NormalizationError(RuntimeError):
    """Ошибка выполнения с безопасным сообщением для консоли."""


def add_parser(sub: argparse._SubParsersAction) -> None:  # type: ignore[type-arg]
    parser = sub.add_parser(
        "judge-normalize",
        allow_abbrev=False,
        help="проверить записи судьи рекламодателей и посчитать пропуски verdict",
        description="Без ключа выводятся только числа — всего, исправит, неоднозначных.",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="добавить пропущенный verdict одной транзакцией с записью в журнал",
    )


async def _scan(session: AsyncSession) -> _Plan:
    plan = _Plan()
    logger = logging.getLogger(judge_facts.__name__)
    thread_id = threading.get_ident()

    def keep_other_messages(record: logging.LogRecord) -> bool:
        # Пропуски этой проверки учитываются в третьем числе команды.
        return record.thread != thread_id or not hasattr(record, "skipped")

    rows = await session.stream(text("SELECT id, facts FROM advertiser_judgements ORDER BY id"))
    try:
        async for batch in rows.partitions(500):
            # Между установкой и снятием фильтра нет передачи управления другим задачам.
            logger.addFilter(keep_other_messages)
            try:
                for number, body in batch:
                    plan.total += 1
                    check = classify_facts(body)
                    if check.status == "ambiguous":
                        plan.ambiguous += 1
                    elif check.status == "fixable":
                        plan.missing.add(number)
            finally:
                logger.removeFilter(keep_other_messages)
            await asyncio.sleep(0)
    finally:
        await rows.close()
    return plan


async def _apply(session: AsyncSession, plan: _Plan) -> None:
    if plan.ambiguous:
        raise _RefusedError("Есть неоднозначные записи. Исправление отменено.")
    if plan.missing:
        result = await session.scalars(
            text(
                "UPDATE advertiser_judgements "
                "SET facts = facts || jsonb_build_object('verdict', '') "
                "WHERE NOT (facts ? 'verdict') RETURNING id"
            )
        )
        changed = list(result)
        if len(changed) != len(plan.missing) or set(changed) != plan.missing:
            raise _RefusedError("Номера исправленных строк не совпали с планом.")

    await AccessRepository(session).record(
        AuditAction.RUN_STARTED,
        target=AUDIT_TARGET,
        stage=Stage.ADVERTISERS,
        details={
            "кто": "консоль",
            "действие": "нормализация записей судьи рекламодателей",
            "всего": plan.total,
            "исправлено": len(plan.missing),
            "неоднозначных": plan.ambiguous,
        },
    )
    await session.flush()


def _check_deadlines(deadline: float, hold_deadline: float) -> None:
    now = asyncio.get_running_loop().time()
    if now >= deadline:
        raise TimeoutError
    if now >= hold_deadline:
        raise _HoldTimeoutError


async def _apply_locked(session: AsyncSession, deadline: float) -> _Plan:
    """Один срок на повторную проверку, исправление, аудит и фиксацию."""
    hold_deadline = asyncio.get_running_loop().time() + HOLD_SECONDS
    timer = asyncio.timeout_at(hold_deadline)
    commit_possible = False

    def check_before_commit(_session: Session) -> None:
        nonlocal commit_possible
        # Предыдущие обработчики могли занять время без переключения задач.
        _check_deadlines(deadline, hold_deadline)
        commit_possible = True

    try:
        async with timer:
            # Предварительный подсчёт мог устареть до получения замка.
            plan = await _scan(session)
            _check_deadlines(deadline, hold_deadline)
            await _apply(session, plan)
            _check_deadlines(deadline, hold_deadline)
            event.listen(session.sync_session, "before_commit", check_before_commit)
            try:
                # Явная фиксация оставляет ожидание результата внутри таймера.
                await session.commit()
            finally:
                event.remove(session.sync_session, "before_commit", check_before_commit)
    except TimeoutError as exc:
        if not timer.expired():
            raise
        if commit_possible:
            raise _CommitTimeoutError from exc
        raise _HoldTimeoutError from exc
    if asyncio.get_running_loop().time() >= hold_deadline:
        raise _CommitTimeoutError
    return plan


async def run_judge_normalize(session: AsyncSession, args: argparse.Namespace) -> int:
    """Команда получает отдельную сессию и управляет всей транзакцией."""
    deadline = asyncio.get_running_loop().time() + TOTAL_SECONDS
    async with asyncio.timeout_at(deadline), session.begin():
        if not args.apply:
            await session.execute(text("SET TRANSACTION READ ONLY"))
        await session.execute(
            text("SELECT set_config('lock_timeout', :limit, true)"),
            {"limit": f"{LOCK_SECONDS}s"},
        )
        await session.execute(
            text("SELECT set_config('statement_timeout', :limit, true)"),
            {"limit": f"{TOTAL_SECONDS}s"},
        )
        plan = await _scan(session)
        if args.apply:
            if plan.ambiguous:
                raise _RefusedError("Есть неоднозначные записи. Исправление отменено.")
            await session.execute(
                text("LOCK TABLE advertiser_judgements IN SHARE ROW EXCLUSIVE MODE")
            )
            plan = await _apply_locked(session, deadline)
        if asyncio.get_running_loop().time() >= deadline:
            raise TimeoutError

    print(plan.total, len(plan.missing), plan.ambiguous)
    return 0


async def _execute(args: argparse.Namespace) -> int:
    """Сохранить причину сбоя без передачи данных драйвера в консоль."""
    try:
        return await in_session(lambda session: run_judge_normalize(session, args))
    except (_RefusedError, TimeoutError):
        raise
    except Exception as exc:
        if isinstance(exc, DBAPIError) and getattr(exc.orig, "sqlstate", None) == "55P03":
            raise _RefusedError(
                "Истёк срок ожидания блокировки. Повторите проверку позже."
            ) from exc
        raise _NormalizationError(
            "Ошибка нормализации. Сверьте доступ к базе и журнал действий."
        ) from exc


async def cmd_judge_normalize(args: argparse.Namespace) -> int:
    try:
        return await _execute(args)
    except _RefusedError as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_REFUSED
    except _HoldTimeoutError:
        print("Истёк срок удержания таблицы. Изменения отменены.", file=sys.stderr)
        return EXIT_HOLD_TIMEOUT
    except _CommitTimeoutError:
        print("Истёк срок при фиксации. Сверьте журнал действий.", file=sys.stderr)
        return EXIT_HOLD_TIMEOUT
    except TimeoutError:
        print("Истёк предел времени нормализации. Сверьте журнал действий.", file=sys.stderr)
        return EXIT_FAILED
    except _NormalizationError as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_FAILED
