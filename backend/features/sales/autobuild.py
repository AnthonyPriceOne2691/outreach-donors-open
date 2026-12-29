"""Автосборка очереди продаж: писем в очереди хватает на ближайший день отправки — без кнопки.

**Сколько нужно** — мощность ящиков продаж в ближайший день отправки, та же, что у прогноза
рассылки на этот день (`outreach/capacity.capacity`): разгон ящиков, закрытый домен (пауза,
выдержка, чужое направление) — ноль, лимиты домена и направления. День — первый, когда первые
письма ещё уходят (`capacity.first_letter_day`: сегодня, если окно получателя сегодня не
закрылось, иначе ближайший день окна); в него же новый ящик пишет первое письмо и начинает разгон.
В очереди меньше — не хватает разницы; столько и собирается, но не больше предела сборки
(`LIMIT_MAX`). Не сутки капов с разгоном, как прежде: закрытый домен и лимиты не пустят столько
писем, а пишет их модель (свой дневной потолок продаж). Не сегодняшний день целиком: в выходной и
после окна письма не уходят, и очередь собирается к ближайшему дню отправки — его мощностью.
Снижение лимита ящика мягкими отказами здесь не в счёте, как и в прогнозе на дни вперёд: оно — на
сутки, а очередь — на день вперёд, и лишнее уйдёт назавтра.

**В очереди — только письма, которые уйдут** (`queued`, ревью стыков отправки). Письмо, собранное
с прежними подписью и адресом «Отправителя» или до правки лида, отправка не пустит («соберите
очередь заново»), а письмо лида, которого сняли (стоп-лист продаж, отклонён) или чей адрес проверен
выдуманным проверяльщиком при живом или не подтверждён (`unknown`), не уйдёт вовсе. Считай проход
их очередью — после правки подписи или пополнения стоп-листа он ждал бы писем, которые не уйдут
никогда, и поток стоял бы молча. Письма первого рода — повод собрать их гипотезу: сборка
пересобирает их на том же месте, как кнопкой; второго — сборка не трогает, и в счёт они не идут.
Адрес судят раньше правки лида — тем же правилом, что сборка и отправка
(`accept_all.first_letter`): письмо лида с неподтверждённым адресом или на accept_all гипотезы, где
у таких адресов частые отказы, пересборка не выпустит, и гипотеза из-за него к сборке не встаёт —
иначе проход каждые десять минут ставил бы пустую сборку.

**Та же сборка, что у кнопки** (`queue_start.start`, задача `queue_jobs.build_sales_queue`):
одна сборка гипотезы за раз, потолок модели продаж — до каждого письма, остановка после трёх
лидов подряд вне коридора — внутри сборки. Проход сверх того:
- не ставит сборку, пока идёт любая сборка продаж: недостача считается по письмам, уже стоящим
  в очереди, и вторая сборка разом собрала бы ту же недостачу ещё раз;
- не ставит, пока потолок модели продаж набран: сборка встала бы на первом письме;
- не собирает гипотезу, чья прошлая сборка встала на серии писем вне коридора, пока человек не
  соберёт её кнопкой, поправив цепочку: иначе каждый проход тратил бы модель на те же лиды впустую;
- не собирает гипотезу час после пустой сборки: ни письма, ни пересборки, а лиды ждут
  (`autobuild_rest.py`, 19.11.2026).

**Между проходами сборку ставит и конвейер «Плана работ»** (`plan_letters.py`) — тем же `step`: есть место
прогону плана — нужная сборка встаёт раньше него, и сбор не ждёт прохода автосборки.

**Какие гипотезы — тем же решением, что сама сборка.** Признака «активна» у гипотезы нет —
собираются те, чьим лидам `ready` без письма сборка напишет первое письмо хоть одному, и те, у кого
в очереди письма, которые сборка соберёт заново. «Напишет» — решение сборки о лиде
(`queue_plan.plan_of`), партией и тем же числом, что «Напишет» вкладки «Рассылка»
(`queue_plan.writable_counts`): лид передан телемаркетологу, в стоп-листе, в «кому не пишем», сайт
в работе у другого направления, адрес держит очистка, цепочки его языка нет или она не целиком, нет
значения подстановки — сборка ему не напишет, и гипотеза ради него к сборке не встаёт. Своё правило
здесь разошлось бы с решением сборки: гипотеза, которой «Напишет» — ноль, оставалась бы кандидатом,
проход каждые десять минут ставил бы сборку без единого письма, а строка автосборки обещала бы
письма, которых не будет. Без письма — и лид, чьё первое письмо снято до отправки
(`off_queue.again`): лида снимали, а он снова «готов», или сайт был в работе у другого направления.

**Недостача — по очереди.** Проход отдаёт всю недостачу одной гипотезе: той, чья сборка (кнопкой
или сама) начиналась давнее всех по журналу; ни разу не собранная — первой. Не хватило её лидов —
следующий проход посчитает недостачу заново и отдаст следующей. «Поровну» требовало бы нескольких
сборок разом или счёта долей между проходами, «по доле ready» отдавало бы всё большой базе, и
малая гипотеза не получала бы писем вовсе.

**План работ — пилот за пилотом** (решение владельца 16.11). Гипотеза плана
(`plan_models.SalesPlanHypothesisModel`) — не кандидат, пока у гипотезы того же плана левее
(`position` меньше) есть лиды, которым сборка напишет первое письмо, — то же «Напишет», что делает
кандидатом её саму. Иначе очередь отдала бы недостачу следующему пилоту, едва у него появились
готовые лиды (ни разу не собранная — первой), и письма пилотов шли бы вперемешку; номер письма —
порядок отправки (`autosend_window.py`), так что сборка пилот за пилотом — это и отправка. Этап
гипотезы не в счёт: у остановленной (`stopped` — бюджет, ключи, «Остановить») новых прогонов нет,
а собранные лиды остались, и сборка им пишет — их письма первыми. Лид, которому сборка не напишет
(нет цепочки его языка, стоп-лист), никого не держит — иначе план встал бы. Письма к пересборке —
не лиды без письма: в очереди они на своём месте (пересборка — на том же), следующего не держат,
а ждущему кандидатства не дают — его сборка писала бы и новым лидам. Первый пилот, которому есть
кому писать, — всегда кандидат: правило не оставляет проход без кандидата, и своих слов на экране
ему не нужно. Гипотеза не из плана и другие планы — как прежде.

**«Кому не пишем» — и здесь** (`not_writing.py`, решение владельца 13.10): письмо лида из списка
не в счёт очереди — отправка его не пустит, — а гипотеза, у которой без письма остались только
такие лиды, не кандидат: сборка их не возьмёт, и проход ставил бы её каждые десять минут впустую.

**Очередь пуста, а собрать нельзя — тревога** (F7, решение владельца 13.10): потолок модели,
серия вне коридора (`Plan.stuck`) или упавшая сборка при включённой автоотправке — одна тревога
при переходе и «прошло» при выходе; память и слова — `autobuild_alarm.py`, проход — `step`.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime

from redis.exceptions import RedisError
from rq import Queue
from rq.exceptions import DuplicateJobError
from sqlalchemy import Exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import aliased

from backend.config import sales as sales_cfg
from backend.config import storage
from backend.features.access.repository import AccessRepository
from backend.features.core import usage, window
from backend.features.core.domain import AuditAction, MessageStatus, Stage
from backend.features.core.models.access import AuditLogModel
from backend.features.core.models.domain import DomainModel
from backend.features.core.models.outreach import MessageModel
from backend.features.letters.chain import FIRST_STEP
from backend.features.outreach.capacity import capacity, first_letter_day
from backend.features.sales import (
    accept_all,
    autobuild_alarm,
    autosend,
    chain,
    connection,
    letter,
    letter_price,
    queue_plan,
    sender,
)
from backend.features.sales.autobuild_alarm import Outcome, Watch
from backend.features.sales.autobuild_rest import EMPTY, rested_empty, streak_stopped
from backend.features.sales.job_holder import holder
from backend.features.sales.lead_edit import edited
from backend.features.sales.models import (
    LeadStatus,
    SalesHypothesisModel,
    SalesLeadModel,
    SalesThreadModel,
)
from backend.features.sales.not_writing import excluded
from backend.features.sales.plan_models import SalesPlanHypothesisModel
from backend.features.sales.policy import zones_of
from backend.features.sales.queue_start import LIMIT_MAX, RUNNING, build_job_id, start
from backend.features.sales.usage_cap import sales_cap
from backend.shared.queue import sales_bulk_queue

logger = logging.getLogger(__name__)

#: Действие в журнале: сборку поставил проход, а не человек (у кнопки — «сборка очереди продаж»).
AUTO = "автосборка очереди продаж"
NO_CANDIDATES = "нет гипотезы с полной цепочкой и лидами, готовыми к письму"
QUEUE_SILENT = "очередь задач не отвечает — идёт ли сборка, сейчас не узнать"


class Stuck(str):
    """Почему не собирается — словами, и автосборка сама не соберёт: потолок модели продаж или
    серия писем вне коридора (F7). Строка как строка: план и экран читают слова как прежде, а
    тревога узнаёт причину по типу."""

    __slots__ = ()


STREAK = Stuck(
    "прошлые сборки гипотез встали: шаблон первого письма не даёт писем в коридоре отличия — "
    "поправьте цепочку и соберите очередь кнопкой, дальше автосборка подхватит"
)


@dataclass(frozen=True, slots=True)
class Plan:
    """Хватает ли очереди на ближайший день отправки и кого собрать — или почему не собирается."""

    #: Мощность ящиков продаж в ближайший день отправки (`needed`).
    need: int
    #: Первых писем продаж в очереди, которые уйдут как есть (`queued`).
    have: int
    hypothesis_id: int | None = None
    name: str = ""
    why: str | None = None
    #: Ближайший день отправки — тот, на который собирается очередь (`needed`).
    day: date | None = None
    #: Первые письма, для которых пока нельзя определить окно получателя.
    zoneless: int = 0
    #: Первые письма с подтверждённым расхождением цены.
    stale_price: int = 0

    @property
    def stuck(self) -> bool:
        """Автосборка сама не соберёт: потолок модели продаж или серия вне коридора (`Stuck`)."""
        return isinstance(self.why, Stuck)

    @property
    def short(self) -> int:
        return max(0, self.need - self.have)

    @property
    def limit(self) -> int:
        """Сколько поставить собрать: недостача, но не больше предела сборки."""
        return min(self.short, LIMIT_MAX)


async def needed(session: AsyncSession, now: datetime) -> tuple[date, int]:
    """Ближайший день отправки и сколько первых писем ящики продаж отправят в него — мощностью
    прогноза рассылки на этот день (`capacity.capacity`, см. модуль)."""
    day = await first_letter_day(session, Stage.SALES, now)
    found = await capacity(session, Stage.SALES, [day], project_first_letter=True, now=now)
    return day, found.days[0].letters


@dataclass(frozen=True, slots=True)
class Queued:
    """Первые письма продаж в очереди глазами отправки: какие уйдут как есть и какие сборка
    соберёт заново. Тем же счётом строка автоотправки узнаёт, что не уйдёт ни одно письмо окна
    (`auto_lines.autosend_line`)."""

    #: Письма, которые уйдут как есть.
    ready: frozenset[int] = frozenset()
    #: Письма с прежней подписью, адресом, ценой или данными лида — к пересборке.
    redo: frozenset[int] = frozenset()
    #: Гипотезы этих писем.
    stale: frozenset[int] = frozenset()
    #: Письма лидов, чей адрес не проверен по-настоящему, не подтверждён или accept_all закрытой
    #: гипотезы: не уйдут, и пересборка не поможет — лида решит очистка или порог
    #: (`accept_all.first_letter`).
    held: frozenset[int] = frozenset()
    #: Без пояса получателя письмо ждёт определения пояса, пересборка его не даст.
    zoneless: frozenset[int] = frozenset()
    #: Часть redo, которую отправка остановит из-за старой цены.
    stale_price: frozenset[int] = frozenset()

    @property
    def going(self) -> int:
        return len(self.ready)


async def queued(session: AsyncSession) -> Queued:
    """Первые письма продаж в очереди: уйдут как есть — в счёт; собраны с прежними подписью и
    адресом или до правки лида (`letter.problem`, `lead_edit.edited` — отказ отправки) — гипотеза
    к сборке; адрес лида не проверен по-настоящему, не подтверждён или accept_all закрытой гипотезы
    (`accept_all.first_letter`) — отдельно, без сборки. Пояс получателя неизвестен — письмо ждёт
    отдельно до определения пояса (`window.zone_of`), вне рабочего окна известного пояса письмо
    остаётся в счёте. Лид снят или в «кому не пишем» (`not_writing.py`) — письмо не учитывается.
    Адрес — раньше правки, как у отправки (`mail._first_problem`)."""
    found = await sender.read(session)
    rows = await session.execute(
        select(MessageModel, SalesLeadModel, DomainModel.host, SalesThreadModel)
        .select_from(MessageModel)
        .join(SalesThreadModel, SalesThreadModel.thread_id == MessageModel.thread_id)
        .join(SalesLeadModel, SalesLeadModel.id == SalesThreadModel.lead_id)
        .join(DomainModel, DomainModel.id == SalesLeadModel.domain_id)
        .where(MessageModel.status == MessageStatus.QUEUED, MessageModel.step == FIRST_STEP)
    )
    ready: set[int] = set()
    redo: dict[int, int] = {}
    held: set[int] = set()
    zoneless: set[int] = set()
    queue = rows.tuples().all()
    shut = await accept_all.closed_for(session, [lead for _, lead, _, _ in queue])
    prices: set[int] = set()
    chains: dict[tuple[int | None, str], chain.Chain] = {}
    for message, lead, host, link in queue:
        if _closed(lead, host):
            continue
        signer = found.in_language(link.language)
        if accept_all.first_letter(lead, shut) is not None:
            held.add(message.id)
        elif window.zone_of(zones_of(lead)) is None:
            zoneless.add(message.id)
        elif _needs_rebuild(message, lead, signer):
            redo[message.id] = lead.hypothesis_id
        elif await _old_price(session, chains, message, lead, host, link, signer):
            prices.add(message.id)
            redo[message.id] = lead.hypothesis_id
        else:
            ready.add(message.id)
    return Queued(
        ready=frozenset(ready),
        redo=frozenset(redo),
        stale=frozenset(redo.values()),
        held=frozenset(held),
        zoneless=frozenset(zoneless),
        stale_price=frozenset(prices),
    )


async def _old_price(
    session: AsyncSession,
    chains: dict[tuple[int | None, str], chain.Chain],
    message: MessageModel,
    lead: SalesLeadModel,
    host: str,
    link: SalesThreadModel,
    signer: sender.Sender,
) -> bool:
    """Правило отправки для первого письма. Цепочка читается один раз на набор и язык."""
    if message.answers_reply_id is not None:
        return False
    key = (link.chain_hypothesis_id, link.language)
    if key not in chains:
        chains[key] = await chain.of_set(session, *key)
    values = letter.values_of(lead, host)
    return letter_price.first_matches(message, signer, chains[key], values) is False


def _needs_rebuild(message: MessageModel, lead: SalesLeadModel, signer: sender.Sender) -> bool:
    """Письмо устарело из-за подписи отправителя или правки лида."""
    return letter.problem(message.body or "", signer) is not None or edited(lead, message)


def _closed(lead: SalesLeadModel, host: str) -> bool:
    """Письмо лида не уйдёт вовсе: лид снят или в «кому не пишем» — сборка его не тронет. Адрес
    не подтверждён — не здесь: такое письмо ждёт очистки (`Queued.held`)."""
    return lead.status is not LeadStatus.READY or excluded(lead.email, host) is not None


async def candidates(
    session: AsyncSession, stale: frozenset[int] = frozenset(), *, now: datetime
) -> list[tuple[int, str]]:
    """Гипотезы, чьим лидам без письма сборка напишет первое письмо хоть одному, — решением самой
    сборки, тем же числом, что «Напишет» вкладки «Рассылка» (`queue_plan.writable_counts`), — или с
    письмами в очереди, которые сборка соберёт заново (`stale`), — по номеру; кроме гипотез плана
    работ, чей черёд не пришёл (`_behind`, пилот за пилотом). Одним запросом."""
    writes = await queue_plan.writable_counts(session, now=now)
    writing = [hypothesis_id for hypothesis_id, count in writes.items() if count > 0]
    rows = await session.execute(
        select(SalesHypothesisModel.id, SalesHypothesisModel.name)
        .where(SalesHypothesisModel.id.in_([*writing, *stale]), ~_behind(writing))
        .order_by(SalesHypothesisModel.id)
    )
    return list(rows.tuples().all())


def _behind(writing: list[int]) -> Exists:
    """Гипотеза плана работ ждёт черёда: левее в том же плане (`position` меньше) стоит гипотеза
    из `writing` — та, чьим лидам сборка ещё напишет первое письмо (см. модуль)."""
    earlier = aliased(SalesPlanHypothesisModel)
    return (
        select(SalesPlanHypothesisModel.id)
        .join(earlier, earlier.plan_id == SalesPlanHypothesisModel.plan_id)
        .where(
            SalesPlanHypothesisModel.hypothesis_id == SalesHypothesisModel.id,
            earlier.position < SalesPlanHypothesisModel.position,
            earlier.hypothesis_id.in_(writing),
        )
        .exists()
    )


async def in_turn(session: AsyncSession, found: list[tuple[int, str]]) -> list[tuple[int, str]]:
    """Гипотезы по очереди: ни разу не собранные — первыми, затем чья сборка начиналась давнее
    всех. Начало сборки — запись журнала с номером её задачи (кнопкой или самой)."""
    targets = {f"job:{build_job_id(hypothesis_id)}": hypothesis_id for hypothesis_id, _ in found}
    rows = await session.execute(
        select(AuditLogModel.target, func.max(AuditLogModel.id))
        .where(
            AuditLogModel.action == AuditAction.RUN_STARTED,
            AuditLogModel.target.in_(list(targets)),
        )
        .group_by(AuditLogModel.target)
    )
    last = {targets[target]: row for target, row in rows.tuples().all() if target is not None}
    return sorted(found, key=lambda item: (last.get(item[0], 0), item[0]))


def _busy(jobs: Queue, hypotheses: list[tuple[int, str]]) -> str | None:
    """Имя гипотезы, чья сборка идёт или ждёт повтора; `None` — ни одной."""
    for hypothesis_id, name in hypotheses:
        job = holder(jobs, build_job_id(hypothesis_id))
        if job is not None and job.get_status() in RUNNING:
            return name
    return None


async def plan(session: AsyncSession, jobs: Queue, *, now: datetime) -> Plan:
    """Хватает ли очереди и кого собрать — без записи и без постановки."""
    queue = await queued(session)
    day, need = await needed(session, now)
    base = Plan(
        need,
        queue.going,
        day=day,
        zoneless=len(queue.zoneless),
        stale_price=len(queue.stale_price),
    )
    if not base.short:
        return base
    found = await _choose(session, jobs, now, queue.stale)
    if isinstance(found, str):
        return replace(base, why=found)
    return replace(base, hypothesis_id=found[0], name=found[1])


async def _choose(
    session: AsyncSession, jobs: Queue, now: datetime, stale: frozenset[int]
) -> tuple[int, str] | str:
    """Чью сборку поставить — или почему ничью, словами."""
    why = await _blocked(session, now)
    if why is not None:
        return why
    found = await candidates(session, stale, now=now)
    if not found:
        return NO_CANDIDATES
    every = await session.execute(select(SalesHypothesisModel.id, SalesHypothesisModel.name))
    try:
        busy = await asyncio.to_thread(_busy, jobs, list(every.tuples().all()))
        resting, idle = await asyncio.to_thread(_resting, jobs, found, now)
    except RedisError as exc:
        logger.warning("продажи: автосборка — очередь задач не ответила", extra={"error": str(exc)})
        return QUEUE_SILENT
    if busy is not None:
        return f"идёт сборка гипотезы «{busy}» — недостача посчитается после неё"
    ready = [item for item in await in_turn(session, found) if item[0] not in resting]
    return ready[0] if ready else idle


def _resting(jobs: Queue, found: list[tuple[int, str]], now: datetime) -> tuple[set[int], str]:
    """Кого автосборка обходит (`autobuild_rest`) и почему никого не собирает, если обходит всех:
    серия вне коридора ждёт человека (`STREAK`), пустая сборка — часа (`EMPTY`)."""
    stuck = {h for h, _ in found if streak_stopped(jobs, h)}
    empty = {h for h, _ in found if rested_empty(jobs, h, now)}
    return stuck | empty, STREAK if stuck else EMPTY


async def _blocked(session: AsyncSession, now: datetime) -> str | None:
    """Что не даёт собирать никого: продажи не подключены или потолок модели продаж набран."""
    missing = await connection.missing(session)
    if missing:
        return f"продажи к почте не подключены — {'; '.join(missing)}"
    try:
        await usage.ensure_llm_within_cap(session, run_id=None, now=now, own=sales_cap())
    except usage.LlmCapExceededError as exc:
        # План спрашивает и экран: строку на смене причины пишет проход (`Said`), а не каждый взгляд.
        logger.debug("продажи: автосборка ждёт — потолок модели", extra={"why": str(exc)})
        return Stuck(exc)
    return None


async def run(session: AsyncSession, jobs: Queue, *, now: datetime) -> Plan:
    """Один проход: не хватает — та же сборка, что у кнопки, с пределом недостачи и записью в
    журнал без автора; хватает или нельзя — план со словами."""
    found = await plan(session, jobs, now=now)
    if found.hypothesis_id is None:
        return found
    try:
        job = await asyncio.to_thread(start, jobs, found.hypothesis_id, found.limit, auto=True)
    except DuplicateJobError:
        logger.info("продажи: автосборка — сборку гипотезы поставили секундой раньше")
        return replace(found, hypothesis_id=None, why=f"сборка «{found.name}» уже идёт")
    except RedisError as exc:
        logger.warning("продажи: автосборка не поставлена", extra={"error": str(exc)})
        return replace(found, hypothesis_id=None, why=QUEUE_SILENT)
    await AccessRepository(session).record(
        AuditAction.RUN_STARTED,
        author_id=None,
        target=f"job:{job.id}",
        details={
            "действие": AUTO,
            "гипотеза": found.name,
            "писем": found.limit,
            "не хватало": found.short,
        },
        # Этап — в записи: журнал прячет её от учётки без права «Продажи» не по словам
        # «действия», которые правят (`access/journal.sales_entry`).
        stage=Stage.SALES,
    )
    await session.commit()
    logger.info(
        "продажи: автосборка поставила сборку",
        extra={"hypothesis_id": found.hypothesis_id, "limit": found.limit, "short": found.short},
    )
    return found


@dataclass
class Said:
    """Почему автосборка не собирает — сказанное журналом последним: строка только при смене."""

    why: str | None = None

    def tell(self, found: Plan) -> None:
        if found.why != self.why and found.why is not None:
            logger.info("продажи: автосборка не собирает — %s", found.why)
        self.why = found.why


SAID = Said()


async def last_started(session: AsyncSession) -> AuditLogModel | None:
    """Запись журнала о последней сборке, поставленной автосборкой: когда, гипотеза, задача."""
    found = await session.execute(
        select(AuditLogModel)
        .where(
            AuditLogModel.action == AuditAction.RUN_STARTED,
            AuditLogModel.details["действие"].astext == AUTO,
        )
        .order_by(AuditLogModel.id.desc())
        .limit(1)
    )
    return found.scalar_one_or_none()


async def _last(session: AsyncSession, jobs: Queue) -> tuple[Outcome | None, str]:
    """Исход последней сборки, поставленной автосборкой, и имя её гипотезы."""
    row = await last_started(session)
    if row is None or row.target is None:
        return None, ""
    job_id = row.target.removeprefix("job:")
    try:
        found = await asyncio.to_thread(autobuild_alarm.outcome_of, jobs, job_id)
    except RedisError as exc:
        logger.warning("продажи: итог автосборки не прочитан", extra={"error": str(exc)})
        return None, ""
    return found, str((row.details or {}).get("гипотеза", ""))


async def step(
    session: AsyncSession, jobs: Queue, *, now: datetime, watch: Watch | None = None
) -> Plan:
    """Проход с памятью: исход прошлой автосборки — до новой (новая сборка той же гипотезы
    займёт номер задачи прежней), проход, строка журнала по смене и — при включённой
    автоотправке — тревога F7 (`autobuild_alarm.py`)."""
    memory = watch or autobuild_alarm.WATCH
    memory.saw(*await _last(session, jobs))
    found = await run(session, jobs, now=now)
    SAID.tell(found)
    if autosend.switched_on():
        await memory.see(await autobuild_alarm.stalled(session, found, memory.failed, now))
    return found


async def tick() -> None:
    """Проход по расписанию (`workers/reaper.py`): тумблеры, своя сессия, очередь долгих задач
    продаж (`sales-bulk`) — та же, что у кнопки сборки."""
    if not (sales_cfg.ENABLED and sales_cfg.AUTOBUILD):
        return
    engine = create_async_engine(storage.DSN)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with factory() as session:
            await step(session, sales_bulk_queue(), now=datetime.now(UTC))
    finally:
        await engine.dispose()
