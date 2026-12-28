"""Ответы DataForSEO: принятые и отклонённые задачи, позиции выдачи, ход покупки.

Вынесено из адаптера (`dataforseo.py`), когда к отложенной очереди прибавились
приоритетная и синхронный запрос (14.10.2026): разбор ответов у всех трёх режимов
один, а запросы и ожидание — свои. Здесь — то, что читает ответ провайдера и
ничего не спрашивает у сети; потерянную платную постановку оценивает в расход
(`estimate_lost`).
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import httpx

from backend.features.core import usage_holds
from backend.features.serp.google_redirect import destination
from backend.features.serp.protocol import (
    SerpProgress,
    SerpResult,
    SerpRows,
    SerpWatch,
    record_refusal,
)
from backend.shared.net.retry import maybe_delivered, reason_of, unsent, unstarted

logger = logging.getLogger(__name__)

#: Код задачи «принята» и код «готово». Всё остальное — отказ, и его
#: надо называть, а не считать пустой выдачей.
TASK_CREATED = 20100
TASK_OK = 20000
#: Задача ещё в работе — законное состояние, ждём дальше.
TASK_IN_QUEUE = (40601, 40602)

#: ⚠ Переключатель счёта позиций в выдаче со смещением (`SerpPages.first > 1`). Провайдер
#: считает `rank_absolute` от первой ОБОЙДЁННОЙ страницы: у страницы 2 позиция 1 — настоящая
#: 11-я. Так в FAQ провайдера «SERP API pricing & depth update», и так показала живая сверка
#: 16.11.2026: счёт позиций — от первой обойдённой страницы. Начнёт провайдер считать сквозь —
#: здесь `False`: сдвиг не прибавляется, и правка на этом кончается (`rank_shift`).
RANK_FROM_CRAWL_START = True


class SerpError(RuntimeError):
    """Провайдер выдачи отказал или ответил непонятным. `permanent` — повтор
    не поможет (ключ, права, страна); без признака — временный сбой. `lost` —
    платная постановка могла дойти и быть оплачена, а ответа нет: адаптер пишет
    оценку (`estimate_lost`) и постановку не повторяет."""

    permanent: bool = False

    def __init__(self, message: str, *, permanent: bool = False, lost: bool = False) -> None:
        super().__init__(message)
        self.permanent = permanent or type(self).permanent
        self.lost = lost


def unreached(exc: httpx.HTTPError, *, paid: bool) -> SerpError:
    """Ответа нет — `SerpError` словами. Несобранный запрос постоянен: повтор соберёт его так
    же. Платная постановка после возможной доставки (обрыв, таймаут чтения) — `lost`."""
    return SerpError(
        f"Провайдер выдачи недоступен: {reason_of(exc)}",
        permanent=unsent(exc),
        lost=paid and maybe_delivered(exc),
    )


def checked(response: httpx.Response, *, paid: bool) -> dict[str, Any]:
    """Тело ответа провайдера — или `SerpError` словами. `paid` — платная постановка:
    исход, после которого задачи могли быть созданы и оплачены, помечается `lost`, —
    5xx, кроме «занят, не начинал» (`net.retry.unstarted`), и тело, которое не разобрать.
    Отказ провайдера кодом в теле — до работы, денег не берёт."""
    status = response.status_code
    if status >= 400:
        # 429 и 503 сюда доходят, уже исчерпав повторы, а 5xx постановки — сразу, без
        # повтора; всё это временно. Прочие 4xx (ключ, права, деньги на счёте, неверный
        # запрос) повтором не лечатся.
        raise SerpError(
            f"Провайдер выдачи ответил {status}: {response.text[:200]}",
            permanent=status < 500 and status not in (408, 429),
            lost=paid and status >= 500 and not unstarted(response),
        )
    try:
        body = response.json()
    except ValueError as exc:
        raise SerpError(
            f"Ответ провайдера не разобран как JSON: {response.text[:200]!r}", lost=paid
        ) from exc
    if not isinstance(body, dict):
        raise SerpError(f"Ждали объект, пришло {type(body).__name__}", lost=paid)
    if body.get("status_code") not in (TASK_OK, None):
        raise SerpError(
            f"Провайдер отказал: {body.get('status_code')} {body.get('status_message')}"
        )
    # bool наследует int. Убираем ложную цену до подсчёта постановки и забора.
    if isinstance(body.get("cost"), bool):
        del body["cost"]
    tasks = body.get("tasks")
    if isinstance(tasks, list):
        for task in tasks:
            if isinstance(task, dict) and isinstance(task.get("cost"), bool):
                del task["cost"]
    return body


async def estimate_lost(watch: SerpWatch, *, operation: str, usd: float) -> None:
    """Платная постановка без ответа (`SerpError.lost`): провайдер мог создать задачи и взять
    деньги, а цены в ответе нет. Оценка по цене сметы — в `watch.lost_usd` до подъёма ошибки
    (отчёт вызывающего читает её в пути сбоя) и строкой `estimated` своей фиксацией. В `spent`
    адаптера её нет: вызывающий записал бы её второй раз фактом (30.11.2026)."""
    watch.lost_usd += usd
    await usage_holds.estimate(operation=operation, amount_usd=usd, topic="выдача")


def rank_shift(skipped: int) -> int:
    """Сколько прибавить к позиции провайдера, чтобы она стала сквозной.

    `skipped` — результатов выдачи до первой обойдённой страницы (`SerpPages.skipped`).
    Единственное место, где решается, как провайдер считает позицию при смещении."""
    return skipped if RANK_FROM_CRAWL_START else 0


class _UnreadableItems(list[Any]):
    """Нарушена структура ответа готовой задачи. Позиций для обхода нет."""


def _ranked_url(item: dict[str, Any]) -> tuple[str, int] | None:
    """Проверить адрес и положительный номер позиции до разбора редиректа."""
    raw, position = item.get("url"), item.get("rank_absolute")
    if not isinstance(raw, str) or not raw.strip():
        return None
    if not isinstance(position, int) or isinstance(position, bool) or position < 1:
        return None
    return raw, position


def _snippet_text(value: object) -> str | None:
    """Сохранить непустой текст в исходном написании."""
    return value if isinstance(value, str) and value.strip() else None


def organic_results(items: Sequence[Any], wanted: int, *, skipped: int = 0) -> list[SerpResult]:
    """Органические позиции из ответа.

    Выдача содержит и карты, и «люди также спрашивают», и рекламу.
    Доноры — только органика; всё остальное пропускается, но пропуск
    не считается ошибкой, это устройство выдачи.

    Позиция — `rank_absolute`, счёт всех элементов страницы, а не одной органики.
    У выдачи со смещением к ней прибавляется пропущенное (`rank_shift`): позиции
    ответа — от начала выдачи, как у покупки без смещения.
    """
    shift = rank_shift(skipped)
    out = SerpRows()
    if isinstance(items, _UnreadableItems | str):
        out.unparsed = 1
        return out
    hidden = 0
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("type"), str):
            out.unparsed += 1
            continue
        if item["type"] != "organic":
            continue
        ranked = _ranked_url(item)
        if ranked is None:
            out.unparsed += 1
            continue
        raw, position = ranked
        url = destination(raw, item.get("breadcrumb"))
        if url is None:
            # Редирект распознан, но адрес сайта скрыт. Предупреждаем о пропуске.
            hidden += 1
            continue
        # Заголовок и описание берём здесь же: провайдер отдаёт их в каждой
        # органической позиции, отдельного запроса они не стоят, а без них
        # судья площадки не по чему судить (`donors/publisher_judge.py`).
        out.append(
            SerpResult(
                position=position + shift,
                url=url,
                title=_snippet_text(item.get("title")),
                description=_snippet_text(item.get("description")),
            )
        )
        if len(out) >= wanted:
            break
    if hidden:
        logger.warning("выдача: редирект Google без адреса сайта, пропущено позиций: %d", hidden)
    return out


def task_items(task: dict[str, Any]) -> tuple[list[Any], int | None]:
    """Позиции готовой задачи и сколько страниц провайдер собрал.
    Пустой результат — законный исход: провайдер отработал и ничего не нашёл."""
    result = task.get("result")
    if result is None or result == []:
        return [], None
    if not isinstance(result, list) or not isinstance(result[0], dict):
        return _UnreadableItems(), None
    first = result[0]
    pages = first.get("pages_count")
    items = first.get("items")
    if items is None:
        items = []
    if not isinstance(items, list):
        return _UnreadableItems(), None
    return list(items), pages if isinstance(pages, int) else None


def live_items(body: dict[str, Any], keyword: str) -> tuple[list[Any], int | None]:
    """Ключ отклонённой задачи остаётся в ответе с отдельной отметкой отказа."""
    tasks = body.get("tasks")
    if not isinstance(tasks, list) or not tasks or not isinstance(tasks[0], dict):
        raise SerpError(f"Ответ по ключу «{keyword}» не разобран: нет задач")
    task = tasks[0]
    status = task.get("status_code")
    if not isinstance(status, int) or isinstance(status, bool):
        return _UnreadableItems(), None
    if status != TASK_OK:
        record_refusal(keyword)
        logger.error(
            "выдача: ключ «%s» отклонён (%s %s)",
            keyword,
            task.get("status_code"),
            task.get("status_message"),
        )
        return [], None
    return task_items(task)


def log_task(keyword: str, cost: float | None, pages: int | None) -> None:
    """Цена и страницы по задаче — чтобы сверить смету с ценой провайдера."""
    logger.info(
        "выдача: «%s» — страниц %s, $%s",
        keyword,
        "?" if pages is None else pages,
        "?" if cost is None else f"{cost:.4f}",
    )


def sort_posted(
    tasks: Sequence[Any],
) -> tuple[dict[str, str], dict[str, str], dict[str, float]]:
    """Разложить ответ постановки: принятые («ключ → номер»), отклонённые
    («ключ → причина») и цены задач («ключ → $»).

    Вынесено из постановки задач: там собиралась и просьба, и разбор
    ответа, и решение об отказе — три темы в одной функции.
    """
    created: dict[str, str] = {}
    refused: dict[str, str] = {}
    costs: dict[str, float] = {}

    for task in tasks:
        if not isinstance(task, dict):
            # Строка без ключа: в ответе её не к чему привязать — причина под пустым ключом.
            refused[""] = f"строка ответа не разобрана: {task!r:.60}"
            continue
        data = task.get("data")
        if not isinstance(data, dict):
            refused[""] = "строка ответа не разобрана из-за неверного типа data"
            continue
        keyword = str(data.get("tag") or "")
        cost = task.get("cost")
        if isinstance(cost, int | float) and not isinstance(cost, bool):
            costs[keyword] = float(cost)
        if task.get("status_code") == TASK_CREATED and task.get("id"):
            created[keyword] = str(task["id"])
        else:
            refused[keyword] = f"{task.get('status_code')} {task.get('status_message')}"

    return created, refused, costs


@dataclass(slots=True)
class Ticker:
    """Счёт хода покупки: «началась» — один раз, дальше — по ключу с ответом."""

    watch: SerpWatch
    total: int
    done: int = 0
    started: bool = False

    async def start(self) -> None:
        if not self.started:
            self.started = True
            await self.watch.progress(SerpProgress(done=self.done, total=self.total))

    async def answered(self, keyword: str, *, cost: float | None, pages: int | None) -> None:
        self.done += 1
        await self.watch.progress(
            SerpProgress(
                done=self.done, total=self.total, keyword=keyword, cost_usd=cost, pages=pages
            )
        )


async def report_refused(
    refused: dict[str, str], costs: dict[str, float], ticker: Ticker, *, none_taken: bool
) -> None:
    """Отклонённые задачи — в журнал и в ход покупки; отклонены все — отказ.

    Отказ провайдера — не пустая выдача. Промолчав, мы получили бы прогон, где
    половина ключей «ничего не нашла». Ключ отклонённой задачи — ответ: ждать
    по нему нечего, и ход покупки его считает.
    """
    said = [f"{keyword}: {reason}" if keyword else reason for keyword, reason in refused.items()]
    logger.error("выдача: провайдер отклонил задачи (%d): %s", len(refused), said[:5])
    for keyword in refused:
        if keyword:
            record_refusal(keyword)
            await ticker.answered(keyword, cost=costs.get(keyword), pages=None)
    if none_taken:
        raise SerpError(f"Провайдер отклонил все задачи пачки: {said[0]}")
