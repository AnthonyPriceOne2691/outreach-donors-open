"""Задача лида рекламодателя в Kommo (`handoff.py`): очередь продаж, своя сессия и свой httpx.

Очередь продаж (`worker-sales`), а не быстрая: сеть и учётка шлюза Kommo — там же, где у передачи лидов
продаж. Подтверждённую временную недоставку повторяет проход по расписанию (`retry_pass`).
При сбое базы очередь может повторить задачу. Перед отправкой `handoff.process` фиксирует попытку
и состояние `unconfirmed`. Повтор задачи перечитывает его и оставляет передачу на сверку.
Постоянный отказ требует исправления причины.

**Учётка — шлюза продаж, тег — свой** (`lead_gateway`): воронка, этап и источник те же, что у лидов
продаж. Модуль продаж здесь только читается: его правка — их работа.

**Настройка негодна — не тишина.** Тег задан, а Kommo продаж не через шлюз: клиент-отказ, и строка
кончается `failed` с тревогой и словами настройки на экране.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import httpx
from redis.exceptions import RedisError
from rq import get_current_job
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.config import outreach as cfg
from backend.config import sales as sales_cfg
from backend.config import storage
from backend.config.startup_checks import ConfigError, check_storage
from backend.features.lead_kommo.handoff import State, deal_number, due, enabled, of_thread, process
from backend.features.runs.failures import described, is_permanent
from backend.features.sales.kommo import KommoClient, KommoGateway
from backend.features.sales.kommo import _gateway_account as sales_gateway_account
from backend.features.sales.kommo_types import (
    LIVE,
    CreatedLead,
    KommoAbilities,
    KommoContact,
    KommoRefusedError,
    NewLead,
)
from backend.shared.alerts import send_alert
from backend.shared.logs import setup_logging
from backend.shared.queue import remember_job_error, sales_queue, with_retries

logger = logging.getLogger(__name__)

#: Путь задачи строкой: очередь импортирует её в воркере (`shared/queue.py`).
JOB = "backend.features.lead_kommo.jobs.send_lead_to_kommo"

_REFUSED = "лиды: повтор сделки рекламодателя в Kommo не поставлен — очередь недоступна"


def queue(row_id: int) -> None:
    """Поставить задачу в очередь продаж; сеть и база — повтор очереди."""
    sales_queue().enqueue(JOB, row_id, **with_retries())


async def queue_soon(row_id: int) -> bool:
    """Задача — в очередь из потока, после коммита строки: `queue` зовёт Redis синхронно, а зовущие —
    в цикле событий (кнопка, проход вида ответа). Не встала — не отказ: строка закоммичена, срок
    прохода стоит, её возьмёт круг повторов (`retry_pass`). Правда — встала сейчас."""
    try:
        await asyncio.to_thread(queue, row_id)
    except Exception as exc:  # noqa: BLE001 — строка закоммичена, её возьмёт круг повторов
        logger.error(  # noqa: TRY400 — трассировка очереди ничего не добавит к причине
            "лиды: задача сделки в Kommo не поставлена — её возьмёт проход по расписанию",
            extra={"lead_kommo": row_id, "error": described(exc)},
        )
        return False
    return True


class _Misconfigured:
    """Шлюз для лидов не собрался: каждый вызов — отказ словами настройки (`failed`, тревога).
    Поиска и примечаний у него нет (`can`), так что дойдёт только сделка; слова у всех вызовов одни."""

    name = "misconfigured"
    can = KommoAbilities(search=False, add_notes=False, note_in_lead=True)

    def __init__(self, why: str) -> None:
        self._words = f"шлюз лидов рекламодателей не собран: {why}"

    async def find_contact(self, email: str) -> KommoContact | None:  # noqa: ARG002 — поиска нет
        raise KommoRefusedError(self._words)

    async def create_complex_lead(self, lead: NewLead) -> CreatedLead:  # noqa: ARG002 — шлюза нет
        raise KommoRefusedError(self._words)

    async def add_note(self, lead_id: int, text: str) -> int:  # noqa: ARG002 — примечаний нет
        raise KommoRefusedError(self._words)

    def lead_url(self, lead_id: int) -> str:  # noqa: ARG002 — сделки не будет, ссылки нет
        return ""


def lead_gateway(http: httpx.AsyncClient, *, tag: str) -> KommoGateway:
    """Шлюз агентства с тегом лидов рекламодателей. Учётка, её проверки и слова отказа — продаж
    (`sales/kommo._gateway_account`), чтобы настройка шлюза жила одним местом. Kommo продаж не через
    шлюз — `ConfigError` словами: лиды рекламодателей идут в Kommo только шлюзом."""
    name = (sales_cfg.KOMMO_PROVIDER or "").strip().lower()
    if name != LIVE or not sales_cfg.KOMMO_GATEWAY_URL:
        raise ConfigError(
            "OUTREACH_LEAD_KOMMO_TAG задан, а Kommo продаж — не шлюз агентства (нужны "
            "SALES_KOMMO_PROVIDER=live и SALES_KOMMO_GATEWAY_URL): лиды рекламодателей идут в Kommo "
            "только шлюзом. Задать шлюз или убрать тег"
        )
    return KommoGateway(http, replace(sales_gateway_account(), tag=tag))


def lead_client(http: httpx.AsyncClient) -> KommoClient:
    """Шлюз с тегом лидов рекламодателей; негодная настройка — клиент-отказ."""
    try:
        return lead_gateway(http, tag=cfg.LEAD_KOMMO_TAG)
    except ConfigError as exc:
        logger.error(  # noqa: TRY400 — трассировка сборки ничего не добавит к словам
            "лиды: шлюз Kommo не собран — передача кончится отказом", extra={"error": str(exc)}
        )
        return _Misconfigured(str(exc))


def _http() -> httpx.AsyncClient:
    """Клиент на одну задачу. Отдельной функцией — её подменяет тест: сети в тестах нет."""
    return httpx.AsyncClient()


async def retry_pass(*, now: datetime | None = None) -> list[int]:
    """Круг повторов: записи, которым пора (`handoff.due`, срок уже сдвинут), — в очередь продаж. Тег
    не задан — круга нет: записи ждут, пока Kommo снова включат. Очередь не ответила — строка в журнал,
    запись возьмёт следующий круг. Отдаёт поставленные номера."""
    if not enabled():
        return []
    engine = create_async_engine(storage.DSN)
    try:
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory() as session:
            rows = await due(session, now=now or datetime.now(UTC))
    finally:
        await engine.dispose()
    queued: list[int] = []
    for row_id in rows:
        try:
            queue(row_id)
        except RedisError as exc:
            logger.error(  # noqa: TRY400 — трассировка Redis ничего не добавит к причине
                _REFUSED, extra={"lead_kommo": row_id, "error": str(exc)}
            )
        else:
            queued.append(row_id)
    if rows:
        logger.info("лиды: повтор сделок рекламодателей в Kommo", extra={"rows": queued})
    return queued


async def run(row_id: int) -> dict[str, object]:
    """Каждый запуск перечитывает строку в собственной сессии.

    При аварии закрытие сессии откатывает только незавершённую транзакцию.
    Зафиксированная до отправки попытка остаётся видна следующей задаче.
    """
    engine = create_async_engine(storage.DSN)
    try:
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with _http() as http, factory() as session:
            client = lead_client(http)
            return await process(session, row_id, client, send_alert)
    finally:
        await engine.dispose()


def send_lead_to_kommo(row_id: int) -> dict[str, Any]:
    """Задача очереди: сделка в Kommo по лиду рекламодателя. Постоянный отказ — итог, прочее — повтор."""
    setup_logging()
    check_storage()
    try:
        return asyncio.run(run(row_id))
    except Exception as exc:
        if not is_permanent(exc):
            job = get_current_job()
            if job is not None:
                remember_job_error(job.id, described(exc))
            raise
        logger.warning(
            "лиды: передача в Kommo не выполнена",
            extra={"lead_kommo": row_id, "error": described(exc)},
        )
        return {"error": described(exc), "permanent": True}


async def confirm_checked(
    session: AsyncSession, *, thread_id: int, reply_id: int, deal_id: int
) -> bool:
    """Привязать сверенную сделку к исходному ответу. Коммитит вызывающий.

    Пока запрос выполняется, его результат может ещё прийти — менять строку нельзя.
    """
    if deal_number(deal_id) is None:
        return False
    row = await of_thread(session, thread_id, lock=True)
    if (
        row is None
        or row.reply_id != reply_id
        or row.state != State.UNCONFIRMED.value
        or row.claimed_at is not None
        or row.kommo_lead_id is not None
    ):
        return False
    row.kommo_lead_id = deal_id
    row.state = State.DONE.value
    row.done_at = datetime.now(UTC)
    row.last_error = None
    row.due_at = None
    return True


async def confirm_command(args: list[str] | None = None) -> None:
    """Ручная сверка без клиента Kommo и очереди.

    python -m backend.features.lead_kommo.jobs --thread N --reply N --checked-deal N
    Номера диалога и исходного ответа берутся из карточки, номер сделки — после сверки.
    """
    parser = argparse.ArgumentParser(description="Закрыть передачу после ручной сверки в Kommo")
    parser.add_argument("--thread", type=int, required=True, help="номер диалога")
    parser.add_argument("--reply", type=int, required=True, help="исходный ответ передачи")
    parser.add_argument("--checked-deal", type=int, required=True, help="номер сверенной сделки")
    options = parser.parse_args(args)
    check_storage()
    engine = create_async_engine(storage.DSN)
    try:
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory.begin() as session:
            changed = await confirm_checked(
                session,
                thread_id=options.thread,
                reply_id=options.reply,
                deal_id=options.checked_deal,
            )
        if not changed:
            parser.error("Проверьте номера и состояние передачи. Изменений нет.")
        logger.info(
            "лиды: передача подтверждена после ручной сверки",
            extra={"thread_id": options.thread, "kommo_lead_id": options.checked_deal},
        )
    finally:
        await engine.dispose()


if __name__ == "__main__":
    setup_logging()
    asyncio.run(confirm_command())
