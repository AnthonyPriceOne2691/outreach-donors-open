"""Выдача прогона гипотезы → кандидаты сбора: один раз за прогон, со строкой расхода.

Выдача — общий путь прогонов доноров (`runs/planning.gather_candidates`): ключи уходят
источнику выдачи пачкой, адреса сводятся к корневым доменам (`domains.host` — ключ дедупа),
у каждого домена — текст его верхней позиции: по нему судит судья сегмента. Своей копии
разбора выдачи нет.

**Платная часть — один раз.** Цена выдачи пишется строкой расхода `sales_serp` в той же
транзакции, что кандидаты и итог выдачи `report.serp`, — он и есть отметка «куплена»
(`bought`): повтор задачи после сбоя и продолжение прогона выдачу заново не покупают
(`collect` завершает этап с `finalize=True`). Отметка — итог в отчёте. Стадия ставится при
входе в этап (`segment_progress.enter`), и «покупаем выдачу» ещё не значит «куплена».

**Пока выдача покупается — её след в строке прогона** (`SerpTrail`, `serp.protocol.SerpWatch`):
ход «готово X из Y ключей» (`report.progress`) и номера задач отложенного режима
(`report.serp.tasks`) — своими коммитами, номера — до опроса. Повтор задачи передаёт их
источнику, и он забирает оплаченное по номерам, а не покупает второй раз. У быстрого режима
(`live`) номеров нет: запрос не идемпотентен, и повтор после сбоя покупает выдачу заново —
прогон говорит это словами (`report.progress.note`) до повтора.

**Выдача упала, успев потратить** (задачи поставлены и списаны или быстрые запросы оплачены, а
забрать не вышло) — потраченное пишется строкой расхода и коммитится сразу, до повтора задачи: откат
унёс бы строку. То же — если после покупки упала запись доменов, кандидатов или итоговый коммит.
После отката перечитываем прогон. Если база сохранила итог, а подтверждение потерялось, расход
уже записан. Иначе сохраняем потраченное отдельной транзакцией. Оно же копится в
`report.serp.paid_usd`, а `report.serp.cost_usd` — всегда сумма журнала по прогону: сразу после сбоя
— оплаченное до него, после покупки — оно и сама покупка (повтор по номерам задач стоит около нуля,
и без этого отчёт назвал бы бесплатной оплаченную выдачу). Его читает панель расхода — сумма в
отчёте прогона и в журнале одна и та же на любом шаге.

**Домен, уже собранный гипотезой, второй раз не заводится**: его не судят и не ищут ему
адрес снова — отчёт называет его «уже в сборе гипотезы». Два прогона одной гипотезы вставляют
кандидатов по очереди — под замком гипотезы до коммита выдачи сразу за вставкой (`CANDIDATES_LOCK`):
порядок кандидатов — порядок выдачи, а вставки в разном порядке ждали бы друг друга по кругу.

**Страницы — с `from_page` прогона по глубину** (`start_page` выдачи): углубление плана работ
не платит второй раз за купленные страницы; у прогона с первой страницы вызов выдачи прежний.
`from_page` задан при заведении и не меняется (`segment_launch`): номера задач в следе покупки —
по ключу, без страниц, и сменённая первая страница забрала бы по ним прежнюю выдачу.

**Перед покупкой — счёт** (`serp/funds.ensure_funds`, слово владельца 16.10.2026): денег на
счету выдачи меньше порога или меньше цены покупки — постоянный отказ словами, ничего не
куплено; счёт мог уйти между сметой и задачей. Цена — ключей, которые проход купит: ключ с
номером задачи прошлой попытки уже оплачен и забирается по номеру, и повтор после сбоя опроса
не встаёт на счету, опустевшем от той же покупки; страниц — тоже покупаемых, а не всей глубины.

**Выдача оплачена, а часть ключей не пришла** (окно опроса источника кончилось: ночью 30.11 две
пачки по 100 ключей волны в одну страницу не дождались за 6 минут) — проход не закрывает покупку
без них: потраченное — строкой расхода, в след — оплаченное, задачи, чья цена записана
(`PAID_TASKS`, `SerpWatch.paid`), и с какого прохода ждём (`LATE_SINCE`); всё — коммитом, и проход
встаёт до повтора задачи (`SerpLateError`, не постоянный отказ). Повтор очередью, затем
продолжение конвейера плана (`plan_failures`: «сбой не прошёл и после повторов» — временное)
забирают их по номерам задач: второй раз не покупают, цену второй раз не пишут. Ждём не дольше
`LATE_WAIT` с первого такого прохода, дальше — итог без них, ключи — в `lost_keywords`, как
раньше (`plan_settle.give_up`). Раньше такой ключ сразу уходил в потерянные: следующий прогон
волны покупал его снова, а после второй потери он считался отработанным — оплачен дважды, не
пришёл ни разу.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from backend.features.core import usage
from backend.features.donors.repository import DonorRepository
from backend.features.runs.planning import Candidates, gather_candidates
from backend.features.sales.segment_models import (
    Lane,
    SalesSegmentCandidateModel,
    SalesSegmentRunModel,
    Stage,
)
from backend.features.sales.segment_progress import KEY as PROGRESS
from backend.features.sales.segment_progress import advanced, noted
from backend.features.serp import funds
from backend.features.serp.modes import SerpMode
from backend.features.serp.protocol import SerpProgress, SerpProvider, SerpWatch

logger = logging.getLogger(__name__)

#: Операция журнала расхода: выдача сбора продаж, единица — доллар.
SERP_OPERATION = "sales_serp"
#: Строк в одной вставке: параметров у Postgres не больше 32 767 на запрос.
CHUNK = 1000
#: Итог выдачи в отчёте прогона; пока выдача покупается — номера задач и оплаченное.
KEY = "serp"
#: Поле итога, которое пишет только законченная покупка: по нему — «куплена». Есть и у
#: итогов прогонов до номеров задач, поэтому старый прогон выдачу второй раз не купит.
BOUGHT_FIELD = "hosts"
#: Ход покупки пишется не чаще раза в секунду: у быстрого режима ответы по ключам идут
#: десятками в секунду, а последний ответ пишется всегда.
PROGRESS_EVERY_S = 1.0
#: Поле следа покупки: номера задач, чья цена уже записана строкой расхода (`SerpWatch.paid`).
PAID_TASKS = "paid_tasks"
#: Замок вставки кандидатов гипотезы: ключ из двух целых — этот тег и номер гипотезы.
CANDIDATES_LOCK = 0x5343414E
#: Поле следа и итога: когда проход впервые не дождался оплаченной выдачи.
LATE_SINCE = "late_since"
#: Сколько ждать оплаченную выдачу с первого прохода, который её не дождался: источник отдаёт
#: задачу по номеру и через часы, а проход между попытками воркер не держит.
LATE_WAIT = timedelta(hours=3)
#: Слова запоздавшей выдачи — в ходе прогона и в остановке задачи, если повторы кончатся.
LATE = (
    "выдача оплачена, а {late} из {total} ключей ещё не пришли — следующий проход заберёт их "
    "по номерам задач и второй раз не купит"
)


class SerpLateError(RuntimeError):
    """Выдача оплачена, а часть ключей не пришла: проход встаёт до повтора задачи, повтор
    заберёт их по номерам (шапка модуля). Не постоянный отказ (`runs/failures.is_permanent`)."""


def purchased(report: Mapping[str, Any]) -> bool:
    """Итог выдачи в отчёте прогона: покупка закончена — её итог лёг в отчёт той же
    транзакцией, что кандидаты и строка расхода."""
    serp = report.get(KEY)
    return isinstance(serp, Mapping) and BOUGHT_FIELD in serp


def bought(run: SalesSegmentRunModel) -> bool:
    """Куплена ли выдача прогона (`purchased`). Нет итога (или в нём пока только номера задач)
    — выдачу покупает следующий проход, с какой бы стадии он ни начинался: прогон,
    остановленный до выдачи, продолжение покупает её, а не идёт к судье без сайтов."""
    return purchased(run.report)


def buying(report: Mapping[str, Any]) -> bool:
    """Покупка выдачи начата и не закончена — идёт или прервана, и следующий проход её доберёт:
    в отчёте её след (номера задач, оплаченное до сбоя) или ход этапа выдачи, а итога нет.
    Так панель расхода говорит «покупка не закончена», а не «цена не записана» все минуты
    очереди провайдера и не «ещё не покупали» посреди быстрой покупки."""
    if purchased(report):
        return False
    progress = report.get(PROGRESS)
    return isinstance(report.get(KEY), Mapping) or (
        isinstance(progress, Mapping) and progress.get("stage") == Stage.SERP
    )


def _partial(run: SalesSegmentRunModel) -> dict[str, Any]:
    """След покупки в отчёте: номера задач и оплаченное до сбоя; итога ещё нет."""
    serp = run.report.get(KEY)
    return dict(serp) if isinstance(serp, dict) and not bought(run) else {}


def _money(amount: float) -> str:
    return f"${amount:.4f}".replace(".", ",")


class SerpTrail:
    """След покупки выдачи в строке прогона: номера задач и ход «X из Y ключей».

    Пишет сессия прохода — она в это время ничем другим не занята (покупка ждёт
    провайдера), а у быстрого режима ответы приходят из параллельных запросов: запись —
    под замком. Сбой записи покупку не роняет (`SerpWatch` пишет его в журнал)."""

    def __init__(self, session: AsyncSession, run: SalesSegmentRunModel) -> None:
        self._session = session
        self._run = run
        self._lock = asyncio.Lock()
        self._said = 0.0
        #: Номера задач, сохранённые в строке прогона этим проходом.
        self.saved: set[str] = set()

    def watch(self) -> SerpWatch:
        """Слушатель покупки — с номерами задач, сохранёнными прошлой попыткой, и теми из них,
        чья цена уже записана (`PAID_TASKS`): их забор расход не удваивает."""
        partial = _partial(self._run)
        tasks = partial.get("tasks")
        known = {str(k): str(v) for k, v in tasks.items()} if isinstance(tasks, dict) else {}
        paid = partial.get(PAID_TASKS)
        counted = {str(task) for task in paid} if isinstance(paid, list) else set()
        return SerpWatch(
            tasks=known, paid=counted, on_posted=self.posted, on_progress=self.progress
        )

    async def posted(self, created: Mapping[str, str]) -> None:
        """Номера только что поставленных задач — в строку прогона до опроса."""
        async with self._lock:
            partial = _partial(self._run)
            tasks = partial.get("tasks")
            merged = {**(tasks if isinstance(tasks, dict) else {}), **created}
            self._run.report = {**self._run.report, KEY: {**partial, "tasks": merged}}
            await self._session.commit()
            self.saved.update(created)

    async def progress(self, event: SerpProgress) -> None:
        """Ход покупки: «покупка началась» и последний ответ — всегда, остальное — не чаще
        `PROGRESS_EVERY_S`."""
        last = event.keyword is None or event.done >= event.total
        if not last and time.monotonic() - self._said < PROGRESS_EVERY_S:
            return
        async with self._lock:
            self._run.report = advanced(self._run, done=event.done, total=event.total)
            await self._session.commit()
            self._said = time.monotonic()


def _rows(
    run: SalesSegmentRunModel, found: Candidates, ids: dict[str, int]
) -> list[dict[str, Any]]:
    rows = []
    for host in found.hosts:
        if host not in ids:
            continue
        page = found.texts.get(host)
        keys = found.found_by.get(host) or []
        rows.append(
            {
                "run_id": run.id,
                "hypothesis_id": run.hypothesis_id,
                "domain_id": ids[host],
                "keyword": keys[0] if keys else None,
                "page_url": page.url if page else None,
                "page_title": page.title if page else None,
                "page_description": page.description if page else None,
                "lane": Lane.PENDING.value,
            }
        )
    return rows


async def _insert_new(session: AsyncSession, rows: Sequence[dict[str, Any]]) -> int:
    """Новые кандидаты гипотезы; уже собранные домены остаются как были."""
    new = 0
    for start in range(0, len(rows), CHUNK):
        statement = (
            insert(SalesSegmentCandidateModel)
            .values(list(rows[start : start + CHUNK]))
            .on_conflict_do_nothing(constraint="uq_sales_segment_candidates_domain")
            .returning(SalesSegmentCandidateModel.id)
        )
        new += len((await session.scalars(statement)).all())
    return new


def provider_mode(provider: SerpProvider) -> str | None:
    """Режим покупки источника строкой (`SerpMode`); источник без режимов — пусто."""
    mode = getattr(provider, "mode", None)
    return mode.value if isinstance(mode, SerpMode) else None


async def _ensure_funds(run: SalesSegmentRunModel, provider: SerpProvider) -> None:
    """Хватит ли счёта на покупку (`funds.ensure_funds`) — по ключам без номера задачи: с номером
    оплачен прошлой попыткой — и по покупаемым страницам. Покупать нечего — счёт не спрашивается."""
    tasks = _partial(run).get("tasks")
    paid = tasks if isinstance(tasks, dict) else {}
    to_buy = [keyword for keyword in run.keywords if keyword not in paid]
    if to_buy:
        pages = run.depth_pages - run.from_page + 1  # покупаемые: с `from_page` по глубину
        await funds.ensure_funds(provider, len(to_buy), pages, provider_mode(provider))


async def collect(
    session: AsyncSession,
    run: SalesSegmentRunModel,
    provider: SerpProvider,
    *,
    finalize: bool = False,
) -> dict[str, Any]:
    """Купить выдачу по ключам прогона и завести кандидатов. При `finalize` завершить этап
    и зафиксировать расход, кандидатов и итог вместе. Иначе коммит за вызывающим. Номера и ход
    коммитит `SerpTrail` по ходу. Денег на счету мало — отказ до покупки (`_ensure_funds`).
    Страницы — с `from_page` прогона по глубину (`start_page`). Оплаченное не пришло — проход
    встаёт до повтора (`SerpLateError`, шапка модуля)."""
    await _ensure_funds(run, provider)
    trail = SerpTrail(session, run)
    watch = trail.watch()
    stored = set(watch.tasks)  # ключи с номерами, сохранёнными прошлой попыткой
    before = getattr(provider, "spent", 0.0)
    try:
        found = await gather_candidates(
            provider,
            run.keywords,
            run.country,
            depth_pages=run.depth_pages,
            start_page=run.from_page,
            watch=watch,
        )
    except Exception:
        spent = max(0.0, getattr(provider, "spent", 0.0) - before)
        await _paid_anyway(
            session,
            run,
            spent,
            kept=bool(watch.tasks) and set(watch.tasks) <= stored | trail.saved,
            mode=provider_mode(provider),
            paid=watch.paid,
            lost=watch.lost_usd,
        )
        raise
    late = [keyword for keyword in found.lost_keywords if keyword in watch.tasks]
    if late and waits(run, now := datetime.now(UTC)):
        spent = max(0.0, getattr(provider, "spent", 0.0) - before)
        words = await _late(
            session,
            run,
            spent,
            late=len(late),
            total=found.keywords + len(found.lost_keywords),  # спрошено: пришли и нет
            paid=watch.paid,
            lost=watch.lost_usd,
            now=now,
        )
        raise SerpLateError(words)
    try:
        new = await _candidates(session, run, found)
        tally = _tally(session, run, provider, found, watch, new)
        if finalize:
            run.report = advanced(run, done=found.keywords, total=found.keywords)
            await session.commit()
    except Exception:
        await session.rollback()
        await session.refresh(run)
        # Подтверждение коммита могло потеряться после записи итога и строки расхода.
        if not bought(run):
            await _paid_anyway(
                session,
                run,
                found.cost_usd,
                kept=bool(watch.tasks) and set(watch.tasks) <= stored | trail.saved,
                mode=provider_mode(provider),
                paid=watch.paid,
                lost=watch.lost_usd,
            )
        raise
    return tally


async def _candidates(session: AsyncSession, run: SalesSegmentRunModel, found: Candidates) -> int:
    """Домены выдачи и новые кандидаты гипотезы — число новых. Хосты — по возрастанию на все пачки
    (`ensure_domains`), кандидаты — порядком выдачи, под замком гипотезы (шапка модуля)."""
    domains = DonorRepository(session)
    ids: dict[str, int] = {}
    hosts = sorted(set(found.hosts))
    for start in range(0, len(hosts), CHUNK):
        ids |= await domains.ensure_domains(hosts[start : start + CHUNK])
    # После замка и до коммита — без сети и без ожидания других замков: замок ждут, и держать его
    # можно только на записи в базу (условие хозяина общего кода, 08.12).
    await session.execute(select(func.pg_advisory_xact_lock(CANDIDATES_LOCK, run.hypothesis_id)))
    return await _insert_new(session, _rows(run, found, ids))


def _tally(
    session: AsyncSession,
    run: SalesSegmentRunModel,
    provider: SerpProvider,
    found: Candidates,
    watch: SerpWatch,
    new: int,
) -> dict[str, Any]:
    """Итог выдачи — в отчёт прогона, её цена — строкой расхода: обе в транзакции вызывающего."""
    if found.cost_usd:
        usage.record(session, operation=SERP_OPERATION, amount_usd=found.cost_usd)
    partial = _partial(run)
    # Оплачено мимо этой покупки: прошлыми проходами до сбоя и постановками без ответа — их
    # оценка (`watch.lost_usd`) в журнале уже есть, и без неё отчёт разошёлся бы с ним.
    paid_before = float(partial.get("paid_usd") or 0.0) + watch.lost_usd
    tally = {
        "keywords": found.keywords,
        "results": found.results,
        "hosts": len(found.hosts),
        "new": new,
        "known": len(found.hosts) - new,
        "dropped": found.dropped,
        "empty_keywords": list(found.empty_keywords),
        "lost_keywords": list(found.lost_keywords),
        # Расход выдачи прогона — за все попытки: оплаченное мимо покупки (выше) и она сама.
        "cost_usd": round(paid_before + found.cost_usd, 4),
        "mode": provider_mode(provider),
        "tasks": partial.get("tasks") or {},
    }
    if paid_before:
        tally["paid_usd"] = round(paid_before, 4)
    if since := partial.get(LATE_SINCE):
        tally[LATE_SINCE] = since  # выдачу ждали с этого прохода
    run.report = {**run.report, KEY: tally}
    return tally


def waits(run: SalesSegmentRunModel, now: datetime) -> bool:
    """Ждать ли оплаченную выдачу ещё проход: не дольше `LATE_WAIT` с прохода, который впервые
    её не дождался; дальше — итог без неё. Отметка не читается — не ждём: лучше потерять
    ключи, как раньше, чем стоять без конца."""
    since = _partial(run).get(LATE_SINCE)
    if since is None:
        return True
    try:
        return now - datetime.fromisoformat(str(since)) < LATE_WAIT
    except (TypeError, ValueError):
        logger.warning(
            "сбор продаж: отметка ожидания выдачи не читается — итог без запоздавших ключей",
            extra={"run": run.id, "value": str(since)[:40]},
        )
        return False


async def _late(
    session: AsyncSession,
    run: SalesSegmentRunModel,
    spent: float,
    *,
    late: int,
    total: int,
    paid: set[str],
    lost: float,
    now: datetime,
) -> str:
    """Выдача оплачена, а `late` ключей не пришли: потраченное этим проходом — строкой расхода;
    в след покупки — оплаченное, задачи с записанной ценой и с какого прохода ждём; слова — в
    ход прогона; всё — коммитом, до повтора задачи (откат унёс бы и строку, и след). Постановки
    без ответа (`lost`) в журнале уже оценкой источника — здесь они только в следе."""
    if spent:
        usage.record(session, operation=SERP_OPERATION, amount_usd=spent)
    partial = _partial(run)
    paid_usd = round(float(partial.get("paid_usd") or 0.0) + spent + lost, 4)
    words = LATE.format(late=late, total=total)
    trail = {
        **partial,
        "paid_usd": paid_usd,
        "cost_usd": paid_usd,
        PAID_TASKS: sorted(paid),
        LATE_SINCE: partial.get(LATE_SINCE) or now.isoformat(),
    }
    run.report = {**noted(run, words), KEY: trail}
    await session.commit()
    logger.warning(
        "сбор продаж: оплаченная выдача не пришла — проход встаёт до повтора",
        extra={
            "run": run.id,
            "late": late,
            "total": total,
            "amount_usd": round(spent, 4),
            "lost_usd": round(lost, 4),
        },
    )
    return words


def _failure_words(spent: float, *, kept: bool, mode: str | None, lost: float = 0.0) -> str:
    """Что будет с оплаченной выдачей на следующем проходе — словами, до него. Постановка без
    ответа (`lost`) номеров задач не оставила: её ключи купятся заново, прочие — по номерам."""
    if lost:
        estimate = f"{_money(lost)} по смете"
        money = f"{_money(spent + lost)}, из них {estimate}" if spent else estimate
        return (
            f"выдача упала после оплаты ({money}: ответ на постановку не пришёл) — ключи без "
            "номера задачи следующий проход купит заново"
        )
    if kept:
        return (
            f"выдача упала после оплаты ({_money(spent)}): номера задач сохранены — следующий "
            "проход заберёт оплаченное по ним и второй раз не купит"
        )
    why = (
        "у быстрого режима номеров задач нет"
        if mode == SerpMode.LIVE
        else "номера задач не сохранились"
    )
    return f"выдача упала после оплаты ({_money(spent)}): {why} — следующий проход купит её заново"


async def _paid_anyway(
    session: AsyncSession,
    run: SalesSegmentRunModel,
    spent: float,
    *,
    kept: bool,
    mode: str | None,
    paid: set[str],
    lost: float,
) -> None:
    """Выдача упала после оплаты: потраченное — строкой расхода и в след покупки (с задачами,
    чья цена в нём, — `PAID_TASKS`), что будет со следующим проходом — словами в ходе прогона;
    всё — коммитом, до повтора задачи. Постановка без ответа (`lost`, оценка источника по
    смете) в журнале уже есть — здесь она только в следе и в словах."""
    if not spent and not lost:
        return
    if spent:
        usage.record(session, operation=SERP_OPERATION, amount_usd=spent)
    partial = _partial(run)
    paid_usd = round(float(partial.get("paid_usd") or 0.0) + spent + lost, 4)
    words = _failure_words(spent, kept=kept, mode=mode, lost=lost)
    # Расход в отчёте — как в журнале уже сейчас, до повтора: прогон может так и остаться
    # остановленным, а панель расхода читает `cost_usd`.
    trail = {**partial, "paid_usd": paid_usd, "cost_usd": paid_usd}
    if paid:
        trail[PAID_TASKS] = sorted(paid)
    run.report = {**noted(run, words), KEY: trail}
    await session.commit()
    logger.warning(
        "сбор продаж: выдача упала после оплаты — расход записан",
        extra={
            "run": run.id,
            "amount_usd": round(spent, 4),
            "lost_usd": round(lost, 4),
            "rebuy": not kept or bool(lost),
            "mode": mode,
        },
    )
