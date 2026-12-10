"""Обходы Этапа 2: кого можно обойти, запуск и ход.

**Запуск кладёт обход в очередь обходов, а не выполняет его.** Обход донора
идёт до получаса; порядок постановки общий с консолью (`crawl/launch.py`):
строка обхода и номер задачи — до постановки, второй незаконченный обход
донора не заводится, отказ очереди закрывает обход с причиной.

**Обходят только принятых доноров со свежей ценой** (`targets.choose`) — тем
же отбором, что предлагает экран. Проверка на сервере, а не только в списке
экрана: оффер «мы дешевле» без свежей цены донора — обещание, которого не
сдержать, отклонённый человеком — не донор, и мимо экрана это не обойти.

Смотреть — под правом `view`, запускать — под `run`: это то же «запустить
работу, которая идёт сама», что и прогон Этапа 1. Весь роутер — ещё и под правом
«Рекламодатели»: обход — начало Этапа 2 (`stage_access.STAGE_TWO`).
"""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.crawls import always
from backend.api.crawls.donor_schemas import (
    BulkBody,
    BulkResult,
    CountsView,
    DonorsView,
    SummaryView,
    UnitsStopView,
    donor_params,
)
from backend.api.crawls.schemas import (
    MAX_HOSTS,
    CrawlRow,
    CrawlsView,
    DeepResult,
    DeepRules,
    DonorDepthView,
    DonorRow,
    LaunchBody,
    LaunchResult,
    NightRow,
    NightView,
    TargetsView,
)
from backend.api.deps import db_session, needs
from backend.api.stage_access import STAGE_TWO
from backend.config import crawl as crawl_cfg
from backend.config import filters
from backend.features.access.repository import AccessRepository
from backend.features.core.domain import AuditAction, Permission
from backend.features.core.models.access import UserModel
from backend.features.crawl import (
    always_switch,
    always_view,
    backlog,
    board,
    deep,
    donor_page,
    night,
    targets,
)
from backend.features.crawl.board import CrawlLine
from backend.features.crawl.donor_page import DonorQuery
from backend.features.crawl.launch import crawl_host, launch
from backend.features.crawl.units_stop import ensure_units, units_stop
from backend.shared.crawl_marks import Held, crawlers_held
from backend.shared.queue import (
    CRAWL_QUEUE_NAME,
    crawl_job_id,
    enqueue_crawl,
    job_positions,
    workers_alive,
)

router = APIRouter(prefix="/crawls", tags=["обходы"], dependencies=[STAGE_TWO])

_viewer = Depends(needs(Permission.VIEW))
_runner = Depends(needs(Permission.RUN))

#: Отбор при проверке запуска — без потолка: проверить надо каждого названного, а с загрузкой
#: доноров списком (29.10.2026) доноров со свежей ценой бывает и больше прежнего потолка в
#: 10 000 — он назвал бы донора из хвоста отбора «не принятым».
_ALL = None


async def _workers() -> int | None:
    """Сколько обходчиков слушает очередь. Клиент Redis синхронный — в пуле потоков, а не
    в цикле событий: зависший Redis иначе держал бы весь процесс API (аудит 10.10.2026)."""
    return await asyncio.to_thread(workers_alive, queue=CRAWL_QUEUE_NAME)


async def _held() -> Held | None:
    """Скольких обходчиков держит сторож нагрузки — тем же пулом потоков, что `_workers`.
    Не спросили — `None`, а не ноль: экран тогда молчит, а не говорит «никого»."""
    return await asyncio.to_thread(crawlers_held)


async def _queue(session: AsyncSession, lines: list[CrawlLine | None]) -> board.QueueState:
    """Занятые обходчики и места показанных ждущих обходов — для строки «в очереди». Место
    спрашивается только у показанных задач (`job_positions`), а не всей очередью: при десяти
    тысячах в очереди экран читал бы её целиком на каждом опросе. Очередь — в пуле потоков, как
    `_workers`: не ответила — у ждущих нет места, а не ошибка экрана."""
    waiting = board.waiting_jobs(line for line in lines if line is not None)
    places = await asyncio.to_thread(job_positions, list(waiting.values()), queue=CRAWL_QUEUE_NAME)
    return board.queue_state(await board.running_count(session), waiting, places)


async def _deep_rules(session: AsyncSession) -> DeepRules:
    """Глубокий обход числами сервера — для окна подтверждения и ответа на запуск."""
    return DeepRules(
        max_pages=crawl_cfg.MAX_PAGES_DEEP,
        max_running=crawl_cfg.DEEP_MAX_RUNNING,
        going=await deep.going(session),
        waiting=await deep.waiting(session),
        typical_sec=await deep.typical_deep_seconds(session),
        max_seconds=crawl_cfg.MAX_SECONDS_DEEP,
    )


@router.get("/targets", response_model=TargetsView, summary="Кого можно обойти")
async def crawl_targets(
    limit: int = Query(default=100, ge=1, le=500),
    _: UserModel = _viewer,
    session: AsyncSession = Depends(db_session),
) -> TargetsView:
    """Доноры со свежей ценой — с последним обходом каждого. Кого нельзя —
    числами и словами, что делать (цену перезапросить, прогон запустить)."""
    found = await board.eligible(session, limit=limit)
    pages = crawl_cfg.MAX_PAGES_PER_DONOR
    workers, held = await _workers(), await _held()
    queue = await _queue(session, [donor.crawl for donor in found.donors])
    return TargetsView(
        donors=[
            DonorRow.of(line, max_pages=pages, queue=queue, workers=workers, held=held)
            for line in found.donors
        ],
        no_price=len(found.chosen.no_price),
        stale_price=len(found.chosen.stale_price),
        supplier=len(found.chosen.supplier),
        notes=targets.explain(found.chosen),
        max_pages=pages,
        workers=workers,
        held=None if held is None else held.count,
        held_reason=None if held is None else held.words,
        health_window=crawl_cfg.HEALTH_WINDOW,
        slow_down_share=crawl_cfg.SLOW_DOWN_SHARE,
        stop_share=crawl_cfg.STOP_SHARE,
        max_seconds_slow=crawl_cfg.MAX_SECONDS_SLOW,
    )


@router.get("", response_model=CrawlsView, summary="Последние обходы и их ход")
async def crawls(
    limit: int = Query(default=20, ge=1, le=100),
    page: int = Query(default=1, ge=1, le=100_000, description="страница журнала обходов"),
    _: UserModel = _viewer,
    session: AsyncSession = Depends(db_session),
) -> CrawlsView:
    pages = crawl_cfg.MAX_PAGES_PER_DONOR
    lines = await board.recent(session, limit=limit, offset=(page - 1) * limit)
    workers, held = await _workers(), await _held()
    queue = await _queue(session, list(lines))
    return CrawlsView(
        rows=[
            CrawlRow.of(line, max_pages=pages, queue=queue, workers=workers, held=held)
            for line in lines
        ],
        active=await board.active_count(session),
        workers=workers,
        held=None if held is None else held.count,
        held_reason=None if held is None else held.words,
        total=await board.total_count(session),
    )


@router.get("/donors", response_model=DonorsView, summary="Доноры вкладки «Обход доноров»")
async def donors(
    query: DonorQuery = Depends(donor_params),
    _: UserModel = _viewer,
    session: AsyncSession = Depends(db_session),
) -> DonorsView:
    """Доноры страницей — с условиями, порядком и счётчиками по статусу и цене на сервере
    (`crawl/donor_page.py`): их тысячи, и вкладка не грузит их целиком. У каждого — где он в
    обходе 24/7 (`crawl/always_view.depths`)."""
    found = await donor_page.page(session, query)
    workers, held = await _workers(), await _held()
    shown = DonorsView.of(
        found,
        query,
        queue=await _queue(session, [row.crawl for row in found.rows]),
        workers=workers,
        held=held,
        typical=await donor_page.typical_seconds(session),
        max_pages=crawl_cfg.MAX_PAGES_PER_DONOR,
        deep=await _deep_rules(session),
    )
    threshold = (await always_switch.state(session)).threshold_pct
    depths = await always_view.depths(
        session, [row.host for row in shown.rows], threshold=threshold
    )
    for row in shown.rows:
        depth = depths.get(crawl_host(row.host))
        row.depth = None if depth is None else DonorDepthView.of(depth)
    return shown


@router.get("/summary", response_model=SummaryView, summary="Обход доноров одной строкой")
async def summary(
    _: UserModel = _viewer,
    session: AsyncSession = Depends(db_session),
) -> SummaryView:
    """Счётчики всей выборки и что идёт — для «Проверки», где вкладки нет, а сводка есть."""
    counts, startable = await donor_page.summary(session)
    return SummaryView(
        counts=CountsView.of(counts),
        startable=startable,
        active=await board.active_count(session),
        workers=await _workers(),
    )


@router.get("/units-stop", response_model=UnitsStopView | None, summary="Стоят ли обходы")
async def crawl_units_stop(
    _: UserModel = _viewer,
    session: AsyncSession = Depends(db_session),
) -> UnitsStopView | None:
    """Стоят ли обходы без юнитов Ahrefs (`crawl/units_stop.py`) — плашкой над всем разделом:
    читает снимок ключа и журнал, Ahrefs не спрашивает. `null` — обходы идут."""
    stop = await units_stop(session)
    return None if stop is None else UnitsStopView(title=stop.title, detail=stop.detail)


@router.get("/night", response_model=NightView, summary="Ночной обход одной строкой")
async def night_round(
    _: UserModel = _viewer,
    session: AsyncSession = Depends(db_session),
) -> NightView:
    """Включён ли круг и что с последним: что считали, что вышло, что осталось."""
    line = await night.latest(session)
    return NightView(
        enabled=crawl_cfg.NIGHT_ROUND_ENABLED,
        window_sec=crawl_cfg.NIGHT_WINDOW_SEC,
        last=None if line is None else NightRow.of(line),
    )


def _why_not(host: str, chosen: targets.Targets) -> str | None:
    """Почему донора не обходим. `None` — обходим."""
    names = {name.lower(): name for name in chosen.hosts}
    if host in names:
        return None
    if host in {name.lower() for name in chosen.stale_price}:
        return (
            f"цена старше {filters.PRICE_TTL_DAYS} дней — сначала перезапрос цены "
            "(«Перезапросить цену»)"
        )
    if host in {name.lower() for name in chosen.no_price}:
        return "цены нет — по донору без цены Этап 2 не запускается; знаете цену — укажите её"
    if host in {name.lower() for name in chosen.supplier}:
        return "донор-поставщик — его рекламодателей не трогаем"
    return "не принятый донор: Этап 2 — по донорам из базы Этапа 1 или заведённым вручную с ценой"


async def _audit_runs(session: AsyncSession, author: UserModel, queued: dict[str, int]) -> None:
    """Запуск — в журнал действий строкой на поставленный обход: кто, какого донора."""
    audit = AccessRepository(session)
    for host, run_id in queued.items():
        await audit.record(
            AuditAction.RUN_STARTED,
            author_id=author.id,
            target=f"crawl:{run_id}",
            details={"этап": "2 — обход донора", "донор": host},
        )


@router.post("", response_model=LaunchResult, summary="Обойти доноров")
async def start(
    body: LaunchBody,
    author: UserModel = _runner,
    session: AsyncSession = Depends(db_session),
) -> LaunchResult:
    """Поставить обходы. Каждый донор — отдельной строкой и задачей; занятый
    и не подходящий называются, а не пропадают молча. Юнитов Ahrefs нет — отказ словами."""
    await ensure_units(session)
    chosen = await targets.choose(session, limit=_ALL)
    asked = list(dict.fromkeys(h.strip().lower().removeprefix("www.") for h in body.hosts))
    refused = {host: why for host in asked if (why := _why_not(host, chosen)) is not None}
    done = await launch(
        session,
        [host for host in asked if host not in refused],
        by=author.email,
        job_id=crawl_job_id,
        enqueue=enqueue_crawl,
    )
    await _audit_runs(session, author, done.queued)
    await session.commit()
    return LaunchResult(
        queued=done.queued,
        busy=done.busy,
        failed=done.failed,
        refused=refused,
        workers=await _workers(),
    )


@router.post("/deep", response_model=DeepResult, summary="Обойти доноров заново, глубоким обходом")
async def start_deep(
    body: LaunchBody,
    author: UserModel = _runner,
    session: AsyncSession = Depends(db_session),
) -> DeepResult:
    """Поставить глубокие обходы: те же условия, что у обычного, но всегда через очередь
    загрузки — она держит предел разом (`crawl/deep.py`). Уже идущий донор называется сразу:
    строка очереди иначе потерялась бы при выдаче. Юнитов Ahrefs нет — отказ словами."""
    await ensure_units(session)
    chosen = await targets.choose(session, limit=_ALL)
    asked = list(dict.fromkeys(crawl_host(host) for host in body.hosts))
    refused = {host: why for host in asked if (why := _why_not(host, chosen)) is not None}
    allowed = [host for host in asked if host not in refused]
    busy = await deep.busy_hosts(session, allowed)
    added = await backlog.add(
        session,
        [host for host in allowed if host not in busy],
        by=author.email,
        author_id=author.id,
        max_pages=crawl_cfg.MAX_PAGES_DEEP,
    )
    await _audit_deep(session, author, added)
    await session.commit()
    return DeepResult(
        asked=len(asked),
        backlog=added,
        busy=busy,
        refused=refused,
        rules=await _deep_rules(session),
    )


async def _audit_deep(session: AsyncSession, author: UserModel, added: int) -> None:
    """Глубокий запуск — в журнал действий: кто и сколько. Обходы заведёт выдача."""
    await AccessRepository(session).record(
        AuditAction.RUN_STARTED,
        author_id=author.id,
        target="crawl_backlog",
        details={
            "этап": f"2 — обход заново, до {crawl_cfg.MAX_PAGES_DEEP} страниц",
            "доноров": added,
        },
    )


@router.post("/donors/crawl", response_model=BulkResult, summary="Обойти всех доноров под фильтром")
async def crawl_filtered(
    body: BulkBody,
    author: UserModel = _runner,
    session: AsyncSession = Depends(db_session),
) -> BulkResult:
    """Поставить в обход всех под условиями вкладки, кого можно обойти сейчас (свежая цена,
    обход не идёт и не ждёт, не в очереди загрузки), — но не больше, чем человек видел на кнопке
    (`expected`). До `MAX_HOSTS` — сразу, как «Обойти отмеченных»; больше — в очередь загрузки
    (`crawl/backlog.py`): она отдаёт доноров свободным обходчикам понемногу, и обход, поставленный
    кнопкой после, идёт первым, а не ждёт за тысячами. Глубокий обход (`deep`) — всегда туда же:
    она держит предел разом (`crawl/deep.py`). Юнитов Ahrefs нет — отказ словами."""
    await ensure_units(session)
    hosts = await donor_page.startable_hosts(session, body.query(), limit=body.expected)
    if body.deep:
        added = await backlog.add(
            session,
            [crawl_host(host) for host in hosts],
            by=author.email,
            author_id=author.id,
            max_pages=crawl_cfg.MAX_PAGES_DEEP,
        )
        await _audit_deep(session, author, added)
        await session.commit()
        return BulkResult(asked=len(hosts), deferred=True, backlog=added, workers=await _workers())
    if len(hosts) > MAX_HOSTS:
        added = await backlog.add(
            session, [crawl_host(host) for host in hosts], by=author.email, author_id=author.id
        )
        await AccessRepository(session).record(
            AuditAction.RUN_STARTED,
            author_id=author.id,
            target="crawl_backlog",
            details={"этап": "2 — обход доноров по фильтру", "доноров": added},
        )
        await session.commit()
        return BulkResult(asked=len(hosts), deferred=True, backlog=added, workers=await _workers())
    done = await launch(session, hosts, by=author.email, job_id=crawl_job_id, enqueue=enqueue_crawl)
    await _audit_runs(session, author, done.queued)
    await session.commit()
    return BulkResult(
        asked=len(hosts),
        deferred=False,
        queued=len(done.queued),
        busy=len(done.busy),
        failed=len(done.failed),
        workers=await _workers(),
    )


# Обход 24/7 (`crawl/always.py`, 17.11.2026): выключатель, порог «мало рекламодателей» и пометка
# донора руками — своим модулем, под тем же правом этапа.
router.include_router(always.router)
