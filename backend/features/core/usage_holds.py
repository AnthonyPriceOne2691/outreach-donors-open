"""Учёт резервов вызовов модели (`shared/llm_spend.py`, 28.11.2026) — строками расхода.

Вызов модели — как авторизация платежа: до HTTP-вызова строка `reserved` худшего случая со сроком,
после — счёт по ответу (`fact`, 30.11.2026: токены, прогон и этап пишет сам вызов), снять или
оставить оценкой (`estimated`); незакрытый к сроку резерв переводит в оценку сторож разбора мёртвых
(`expire`, `workers/reaper.py`). Потолки модели (`usage.py`) считают все строки — счёт, резервы и
оценки — одной суммой; остаток полем по-прежнему не хранится.

**Строгий потолок** (30.11.2026): резерв пишется, только если худший случай вызова помещается в
потолок вместе с потраченным за сутки (`_room`), — проверка и запись одной транзакцией под замком
части (`pg_advisory_xact_lock`): два вызова одной части не впишутся в один остаток оба. Не
помещается — `LlmCapExceededError`, тот же отказ, что у предварительной проверки
(`usage.ensure_llm_within_cap`, она остаётся ранним выходом). Блок «Расхода» сохранён — лимит части;
нет — общий потолок `.env` под одним замком на все части (свои потолки частей в `.env` строго не
держатся: их числа знают модули частей); потолок прогона — когда прогон назван областью вызова.

Подключается сам (`llm_spend.attach`), когда процесс импортирует расход (`usage.py`, в конце).

Платный вызов данных без ответа (выдача, Hunter; 30.11.2026) резерва не держит — у него нет худшего
случая до вызова, зато цена запроса известна по смете: после потери вызывающий пишет её строкой
`estimated` той же своей фиксацией (`estimate`).
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, time, timedelta

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import llm as llm_cfg
from backend.features.core import llm_caps, usage
from backend.features.core.domain import Stage, UsageProvider
from backend.features.core.models.ops import (
    USAGE_ESTIMATED,
    USAGE_FACT,
    USAGE_RESERVED,
    UsageRecordModel,
)
from backend.shared import llm_spend
from backend.shared.database.base import SessionFactory
from backend.shared.numbers import spaced

logger = logging.getLogger(__name__)


#: Замок резерва — «LLMR» байтами плюс номер части (`llm_caps.PARTS`); общий потолок `.env` —
#: один замок на все части (`GENERAL_LOCK`): его сумма — по всем частям.
RESERVE_LOCK = 0x4C4C4D52_0000
GENERAL_LOCK = RESERVE_LOCK + len(llm_caps.PARTS)


class _Ledger:
    """Учёт резервов вызовов модели (`shared/llm_spend.py`, 28.11.2026) — строками расхода.

    Резерв — строка `reserved` худшего случая со сроком, прогоном и этапом области вызова, своей
    сессией и своей фиксацией до HTTP-вызова, если вызов помещается в потолок (`_room`): падение
    вызывающего её не откатит, и потолки видят вызов «в пути». Расчёт: ответ пришёл — строка
    становится счётом (`fact`: токены ответа), отказ заведомо бесплатен — удаляется, иначе
    становится оценкой (`estimated`). Снять и оставить оценкой — только из `reserved`: оценку
    сторожа (`expire`) поздний отказ не тронет, а поздний ответ заменит её счётом. Операция —
    только модели: иначе резерв ушёл бы в чужой счёт."""

    async def reserve(self, hold: llm_spend.Hold) -> int:
        if usage.OPERATION_PROVIDERS.get(hold.operation) is not UsageProvider.LLM:
            raise usage.UnknownOperationError(
                f"Операция «{hold.operation}» — не операция модели: резерв вызова ушёл бы "
                f"в чужой счёт. Назовите операцию модели из OPERATION_PROVIDERS."
            )
        async with SessionFactory() as session:
            await _room(session, hold)
            entry = usage.model_row(
                session,
                operation=hold.operation,
                tokens=hold.tokens,
                run_id=hold.run_id,
                stage=hold.stage,
                state=USAGE_RESERVED,
            )
            entry.call_id = hold.call_id
            entry.deadline = datetime.now(UTC) + timedelta(seconds=hold.deadline_sec)
            await session.commit()
            return entry.id

    async def fact(self, hold_id: int, tokens: int) -> None:
        async with SessionFactory() as session:
            await session.execute(
                update(UsageRecordModel)
                .where(
                    UsageRecordModel.id == hold_id,
                    UsageRecordModel.state.in_((USAGE_RESERVED, USAGE_ESTIMATED)),
                )
                .values(state=USAGE_FACT, units=tokens, deadline=None)
            )
            await session.commit()

    async def release(self, hold_id: int) -> None:
        async with SessionFactory() as session:
            await session.execute(
                delete(UsageRecordModel).where(
                    UsageRecordModel.id == hold_id, UsageRecordModel.state == USAGE_RESERVED
                )
            )
            await session.commit()

    async def keep(self, hold_id: int) -> None:
        async with SessionFactory() as session:
            await session.execute(
                update(UsageRecordModel)
                .where(UsageRecordModel.id == hold_id, UsageRecordModel.state == USAGE_RESERVED)
                .values(state=USAGE_ESTIMATED, deadline=None)
            )
            await session.commit()


#: Учёт резервов этого процесса (подключается при импорте — конец модуля).
LEDGER = _Ledger()


def part_of_operation(operation: str) -> str:
    """Часть потолка операции модели (`usage.PART_OPERATIONS`)."""
    return next(
        (part for part, names in usage.PART_OPERATIONS.items() if operation in names),
        llm_caps.PART_OUTREACH,
    )


async def _room(session: AsyncSession, hold: llm_spend.Hold) -> None:
    """Строгий потолок (шапка модуля): худший случай вызова вместе с потраченным за сутки UTC —
    счёт, резервы и оценки — в пределах потолка, иначе `LlmCapExceededError`. Замок держится до
    фиксации резерва: следующий вызов той же части считает уже с ним."""
    await llm_caps.refresh(session)
    moment = datetime.now(UTC)
    since = datetime.combine(moment.date(), time.min, tzinfo=UTC)
    part = part_of_operation(hold.operation)
    saved = llm_caps.block()
    if saved is not None:
        await session.execute(
            select(func.pg_advisory_xact_lock(RESERVE_LOCK + llm_caps.PARTS.index(part)))
        )
        if saved.general is not None:
            spent = await usage.spent_by_part(session, since=since)
            words = f"лимита раздела «{llm_caps.TITLES[part]}» на сегодня"
            _fits(hold, spent[part], saved.limit(part), words, llm_caps.after_part(moment))
    else:
        await session.execute(select(func.pg_advisory_xact_lock(GENERAL_LOCK)))
        general = llm_caps.daily_cap()
        if general:
            spent_all = await usage.llm_tokens_spent(session, since=since)
            words = "потолка расхода на модель за день"
            _fits(hold, spent_all, general, words, llm_caps.after_cap(moment))
    if llm_cfg.RUN_TOKEN_CAP and hold.run_id is not None:
        spent_run = await usage.llm_tokens_spent(session, run_id=hold.run_id)
        words = f"потолка расхода на модель за прогон №{hold.run_id}"
        then = "поднять потолок прогона может администратор"
        _fits(hold, spent_run, llm_cfg.RUN_TOKEN_CAP, words, then)


def _fits(hold: llm_spend.Hold, spent: int, cap: int, words: str, then: str) -> None:
    """Худший случай вызова помещается в остаток потолка — или отказ словами: сколько осталось и
    сколько нужно вызову. Журналу — числа и метка вызова."""
    if spent + hold.tokens <= cap:
        return
    logger.warning(
        "%s: вызову модели не хватает %s",
        hold.topic,
        words,
        extra={"operation": hold.operation, "spent": spent, "cap": cap, "tokens": hold.tokens},
    )
    raise usage.LlmCapExceededError(
        f"не хватает {words}: осталось {spaced(max(0, cap - spent))} из {spaced(cap)} токенов, "
        f"а вызову нужно до {spaced(hold.tokens)} — {then}"
    )


async def expire(session: AsyncSession, *, now: datetime) -> int:
    """Резервы, не закрытые к сроку, — в оценку (разбор мёртвых, `workers/reaper.py`): процесс
    упал посреди вызова или не записал расчёт. Провайдер мог взять деньги, и цифра остаётся в
    расходе. Сколько переведено; фиксирует вызывающий."""
    rows = (
        await session.execute(
            update(UsageRecordModel)
            .where(UsageRecordModel.state == USAGE_RESERVED, UsageRecordModel.deadline < now)
            .values(state=USAGE_ESTIMATED, deadline=None)
            .returning(
                UsageRecordModel.id,
                UsageRecordModel.operation,
                UsageRecordModel.units,
                UsageRecordModel.call_id,
            )
        )
    ).all()
    for hold_id, operation, units, call_id in rows:
        logger.warning(
            "резерв вызова модели №%s не закрыт к сроку — оставлен оценкой: %s токенов (%s)",
            hold_id,
            spaced(units or 0),
            operation,
            extra={"call_id": call_id, "operation": operation, "tokens": units},
        )
    return len(rows)


async def estimate(
    *,
    operation: str,
    topic: str,
    units: int | None = None,
    amount_usd: float | None = None,
    stage: Stage | None = None,
) -> None:
    """Платный вызов данных без ответа — строка оценкой (`estimated`) своей фиксацией.

    Запрос мог дойти, и провайдер мог взять деньги, а счёта в ответе нет: цену называет
    вызывающий по смете. Своя сессия — как у резерва модели: откат вызывающего строку не снимет,
    и потолки её увидят. Не записалась — строка журнала, без исключения: вызов уже сделан,
    а сбой учёта не должен отменять полученное."""
    where = {"operation": operation, "units": units, "amount_usd": amount_usd}
    try:
        async with SessionFactory() as session:
            entry = usage.record(
                session, operation=operation, units=units, amount_usd=amount_usd, stage=stage
            )
            entry.state = USAGE_ESTIMATED
            await session.commit()
    except Exception:  # вызов уже сделан: о трате остаётся сказать журналу
        logger.exception("%s: оценка потерянного платного вызова не записана", topic, extra=where)
        return
    logger.warning("%s: ответ потерян — в расход оценкой", topic, extra=where)


llm_spend.attach(LEDGER)
