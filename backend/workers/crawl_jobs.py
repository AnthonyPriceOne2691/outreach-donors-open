"""Задачи Этапа 2: обход донора (`crawl_donor`) и пересчёт кандидатов (`judge_crawl`).

**Обход — в своей очереди** (`crawl`) у своего сервиса (`crawler`, N процессов).
Он идёт до получаса, и в общей очереди занял бы единственный воркер: разбор
ответов и сборка писем ждали бы его.

**Пересчёт — короткой задачей в общую очередь** (`runs`). В нём платный шаг —
DR у Ahrefs, ключ общий с соседней системой, а ограничитель частоты живёт
в памяти процесса: платное идёт из одного места по одному, а не из четырёх
обходчиков разом.

Задача — тонкая обёртка над ядром, как и в `workers/jobs.py`: порядок обхода
живёт в `crawl/walk.py`, пачки и чекпоинт — в `crawl/progress.py`, запись —
в `crawl/repository.py`, разбор мёртвых — в `crawl/lifecycle.py`.

**Выкатка не обрывает обход.** Сервис передаёт просьбу докера остановиться
процессу задачи (`workers/crawler.py`), обработчик ставит флаг (`ask_to_stop`),
обход дописывает пачку на границе страницы и выходит с чекпоинтом, а задача
ставит себе продолжение. Флаг — на процесс: rq выполняет каждую задачу
в свежем дочернем процессе, и флаг рождается чистым.

**Часть обхода 24/7** (`crawl/always_part.py`) — тот же обход, но начинается с чекпоинта цепочки
донора, кончается ещё и ночью или паузой — штатно, без продолжения, — и в конце отдаёт цепочке
открытое и очередь ссылок.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
from collections import Counter
from types import FrameType
from typing import Any

from rq import get_current_job
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.config import ahrefs as ahrefs_cfg
from backend.config import crawl as cfg
from backend.config import storage
from backend.config.startup_checks import check_crawl, check_storage
from backend.features.ahrefs.client import AhrefsClient
from backend.features.ahrefs.units import UsageCollector
from backend.features.contacts.browser import PlaywrightRenderer
from backend.features.core.domain import CrawlStatus
from backend.features.core.models.crawl import CrawlRunModel
from backend.features.crawl import always_part
from backend.features.crawl.always_part import Part
from backend.features.crawl.big_sites import capped_ratings, journal
from backend.features.crawl.deep import Ceilings, ceilings_of
from backend.features.crawl.fetch import PageCascade
from backend.features.crawl.gate import judge_run
from backend.features.crawl.lifecycle import FAILURE_KEY, REASON_KEY, heartbeat, noted
from backend.features.crawl.progress import Batch, Checkpoint, CrawlInterruptedError, Progress
from backend.features.crawl.render import RenderService
from backend.features.crawl.report import CrawlReport
from backend.features.crawl.repository import finish_crawl, save_batch
from backend.features.crawl.spend import JournalSpending
from backend.features.crawl.walk import DonorCrawler
from backend.features.runs.failures import described
from backend.features.runs.reasons import explained
from backend.shared.logs import setup_logging
from backend.shared.net.url_guard import guarded_client
from backend.shared.queue import (
    CRAWL_JOB_MARGIN_SEC,
    JUDGE_CRAWL_JOB,
    crawl_job_id,
    enqueue_crawl,
    quick_queue,
    with_retries,
)

logger = logging.getLogger(__name__)

#: Сколько соединений с базой держит один обход: основная запись и удар
#: о жизни; опрос выключателя части 24/7 (`always_part.watch`) — короткий, ему
#: хватает запасного. Обходчиков N, и пул по умолчанию (5 + 10) на каждого съел бы
#: потолок соединений базы (`docker-compose.prod.yml`) уже на десятке обходчиков.
POOL_SIZE = 2

_STOP = threading.Event()


def ask_to_stop(_signum: int | None = None, _frame: FrameType | None = None) -> None:
    """Обработчик SIGTERM в процессе задачи: остановиться на границе страницы."""
    _STOP.set()


def stop_requested() -> bool:
    return _STOP.is_set()


def crawl_donor(crawl_run_id: int) -> dict[str, Any]:
    """Обойти донора по строке обхода — с начала или с чекпоинта.

    Довод один — номер обхода: хост и чекпоинт лежат в строке, и продолжение
    ставит ту же задачу с тем же доводом.
    """
    setup_logging()
    check_storage()
    check_crawl()
    return asyncio.run(_crawl(crawl_run_id))


async def _crawl(run_id: int) -> dict[str, Any]:
    engine = create_async_engine(storage.DSN, pool_size=POOL_SIZE, max_overflow=1)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        taken = await _take(factory, run_id)
        if isinstance(taken, dict):
            return taken
        host, point, ceilings, part = taken
        try:
            report = await _walk(factory, run_id, host, point, ceilings, part)
        except CrawlInterruptedError as exc:
            logger.info("обход №%s (%s): %s", run_id, host, exc)
            return await _requeue(factory, run_id, exc.checkpoint)
        except Exception as exc:
            # Не глушим: очередь видит падение, разбор мёртвых продолжит обход
            # с чекпоинта. Причина — в строке обхода уже сейчас.
            await _note(factory, run_id, f"сбой, будет продолжен: {explained(exc)}", exc)
            raise
        stats = await _finish(factory, run_id, report, part)
        return {
            "crawl": run_id,
            "host": host,
            "outcome": report.outcome.value,
            "pages": len(report.pages),
            "links": stats["links_found"],
            "judge_job": _judge_later(run_id),
        }
    finally:
        await engine.dispose()


def _judge_later(run_id: int) -> str | None:
    """Пересчёт кандидатов — в общую очередь. Обход уже записан «done», и падать
    из-за молчащей очереди здесь незачем: кандидатов досчитает `outreach advertisers`."""
    try:
        return str(quick_queue().enqueue(JUDGE_CRAWL_JOB, run_id, **with_retries()).id)
    except Exception:
        logger.exception(
            "обход №%s закончен, но пересчёт кандидатов не поставлен — "
            "досчитать: outreach advertisers --run %s",
            run_id,
            run_id,
        )
        return None


async def _take(
    factory: async_sessionmaker[AsyncSession], run_id: int
) -> tuple[str, Checkpoint | None, Ceilings, Part | None] | dict[str, Any]:
    """Взять обход: «идёт», номер этой задачи. Законченный — не трогать. Потолки — из строки
    обхода: продолжение глубокого обхода (`deep.py`) держит те же, что его начало. Часть обхода
    24/7 начинается с чекпоинта цепочки донора (`always_part.prepare`)."""
    async with factory() as session:
        run = await session.get(CrawlRunModel, run_id)
        if run is None:
            logger.warning("обход №%s: строки нет — задаче нечего делать", run_id)
            return {"crawl": run_id, "missing": True}
        if run.status not in (CrawlStatus.QUEUED, CrawlStatus.RUNNING):
            logger.warning("обход №%s уже %s — задача не нужна", run_id, run.status.value)
            return {"crawl": run_id, "skipped": run.status.value}
        job = get_current_job()
        run.status = CrawlStatus.RUNNING
        run.job_id = job.id if job is not None else run.job_id
        host, point, ceilings = run.host, Checkpoint.of(run.checkpoint), ceilings_of(run.max_pages)
        part = None
        if run.depth_part is not None:
            point, ceilings, part = await always_part.prepare(session, run)
        await session.commit()
    logger.info("обход №%s (%s): %s", run_id, host, "продолжение" if point else "начало")
    return host, point, ceilings, part


async def _walk(
    factory: async_sessionmaker[AsyncSession],
    run_id: int,
    host: str,
    point: Checkpoint | None,
    ceilings: Ceilings,
    part: Part | None = None,
) -> CrawlReport:
    async def flush(batch: Batch) -> None:
        stored = None if part is None else part.stored(batch.checkpoint)
        async with factory() as session:
            await save_batch(session, run_id, batch, stored=stored)
            await session.commit()

    progress = Progress(
        flush=flush,
        resume=point,
        stop=stop_requested,
        every_pages=ceilings.batch_pages,
        every_sec=ceilings.batch_sec,
    )
    beat = asyncio.create_task(heartbeat(factory, run_id))
    # Часть обхода 24/7 кончается ещё и ночью или паузой: выключатель спрашивается своей задачей.
    switch = None if part is None else asyncio.create_task(always_part.watch(factory, part))
    if part is not None:
        progress.pause = part.paused
    try:
        async with contextlib.AsyncExitStack() as stack:
            # Браузер — только когда включён: без этого условия каждая задача
            # искала бы необязательный пакет и предупреждала о его отсутствии.
            renderer = (
                await stack.enter_async_context(PlaywrightRenderer())
                if cfg.BROWSER_ENABLED
                else None
            )
            client = await stack.enter_async_context(guarded_client(timeout=cfg.PAGE_TIMEOUT_SEC))
            # Платные уровни — прокси из настройки и сервис рендеринга пустых страниц —
            # с журналом расхода и своим потолком Этапа 2 (`crawl/spend.py`).
            cascade = PageCascade(
                client,
                renderer=renderer,
                browser_enabled=renderer is not None,
                identify=cfg.IDENTIFY,
                render=RenderService.from_settings(client),
                spending=JournalSpending(factory),
            )
            crawler = DonorCrawler(
                client,
                cascade=cascade,
                max_pages=ceilings.pages,
                max_attempts=ceilings.attempts,
                max_seconds_slow=ceilings.seconds,
                sitemap_ceilings=(ceilings.sitemap_files, ceilings.sitemap_urls),
            )
            try:
                # Предел зависания — по своему сроку, а не по таймауту очереди: он один на все
                # задачи и по глубокому обходу (`shared/queue.crawl_job_timeout`) вышел бы
                # обычному обходу на сутки вместо прежних часов. Вышел — как падение задачи:
                # разбор мёртвых продолжит с чекпоинта.
                async with asyncio.timeout(ceilings.seconds + CRAWL_JOB_MARGIN_SEC):
                    return await crawler.crawl(host, progress)
            finally:
                await crawler.aclose()
    finally:
        beat.cancel()
        if switch is not None:
            switch.cancel()


async def _requeue(
    factory: async_sessionmaker[AsyncSession], run_id: int, point: Checkpoint
) -> dict[str, Any]:
    """Остановлен просьбой (выкатка) — поставить продолжение. Не неудача:
    продолжений разбора не тратит. Номер задачи записан до постановки."""
    job_id = crawl_job_id(run_id)
    reason = f"остановлен на {len(point.pages)} страницах (выкатка или перезапуск) — продолжится"
    async with factory() as session:
        run = await session.get(CrawlRunModel, run_id)
        if run is not None:
            run.status, run.job_id = CrawlStatus.QUEUED, job_id
            run.stats = noted(run, **{REASON_KEY: reason})
            await session.commit()
    enqueue_crawl(run_id, job_id)
    logger.info("обход №%s: %s, задача %s", run_id, reason, job_id)
    return {"crawl": run_id, "interrupted": True, "pages": len(point.pages), "next_job": job_id}


async def _note(
    factory: async_sessionmaker[AsyncSession], run_id: int, reason: str, failed: BaseException
) -> None:
    """Причина сбоя — в строку обхода. Своя сессия: прежняя могла сломаться
    вместе с задачей. Сбой записи не глушит исходную ошибку."""
    try:
        async with factory() as session:
            run = await session.get(CrawlRunModel, run_id)
            if run is not None:
                run.stats = noted(
                    run, **{REASON_KEY: reason[:500], FAILURE_KEY: described(failed)[:500]}
                )
                await session.commit()
    except Exception:
        logger.exception("обход №%s: причину «%s» записать не удалось", run_id, reason[:120])


async def _finish(
    factory: async_sessionmaker[AsyncSession],
    run_id: int,
    report: CrawlReport,
    part: Part | None = None,
) -> dict[str, Any]:
    """Закрыть обход исходом; часть обхода 24/7 — ещё и отдать цепочке донора открытое и очередь
    (`always_part.finish`): её чекпоинт берётся до того, как конец обхода его сотрёт."""
    async with factory() as session:
        run = await session.get(CrawlRunModel, run_id)
        if run is None:
            raise ValueError(f"обход №{run_id} исчез из базы до конца обхода")
        own = run.checkpoint
        stats = await finish_crawl(session, run, report)
        if part is not None:
            await always_part.finish(session, run, part, report, own)
        await session.commit()
    return stats


def judge_crawl(crawl_run_id: int) -> dict[str, Any]:
    """Посчитать кандидатов законченного обхода — сразу после него, без кнопки.

    DR для «DR выше порога — не пишем» спрашивается, если есть ключ и пускает месячный кап
    (`big_sites.capped_ratings`); расход — в журнал той же транзакцией, что и вердикты,
    расходом Этапа 2.
    """
    setup_logging()
    check_storage()
    return asyncio.run(_judge(crawl_run_id))


async def _judge(run_id: int) -> dict[str, Any]:
    engine = create_async_engine(storage.DSN)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    spent = UsageCollector()
    client = AhrefsClient(on_usage=spent) if ahrefs_cfg.API_KEY else None
    try:
        async with factory() as session:
            ratings = capped_ratings(client, session) if client is not None else None
            candidates = await judge_run(session, run_id, ratings=ratings)
            journal(session, spent)
            await session.commit()
    finally:
        if client is not None:
            await client.aclose()
        await engine.dispose()
    verdicts = Counter(candidate.verdict.value for candidate in candidates)
    return {"crawl": run_id, "candidates": len(candidates), "by_verdict": dict(verdicts)}
