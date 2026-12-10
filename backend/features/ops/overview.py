"""Главная: сколько чего в базе и что ждёт человека — одним запросом.

Числа здесь не свои. Каждое посчитано тем же правилом, что на экране,
где его видят подробно: состояние диалога — функцией списка диалогов,
очередь форм — функцией экрана форм, расход — таблицей экрана расхода.
Своё правило для главной разошлось бы с экраном при первой правке одного
из них, и сводка показывала бы «ждут разбора 3» над списком, где их два.

**«Ждут человека» отдельно от остального.** Сводка отвечает на два
вопроса: где мы и что делать сейчас. Работа, спрятанная среди итогов,
выглядит итогом — и человек закрывает вкладку.

**Доноры — воронка от проверенных доменов до цены** (решение 26.09.2026).
Запись в `donors` есть у каждого домена, за чьи метрики заплатил прогон, —
это «проверено доменов», а не доноры. Донор — принятый человеком
(`donors/standing.py`), и всё, что ниже него в воронке, — адрес, письмо,
ответ, цена — считается среди доноров: плитка «С адресом» и список
`/donors?has_contact=true` отвечают на один вопрос одним числом. Адреса,
найденные до правила «ищем только принятым», в воронку не входят — пока
домен не принят, он не донор, и адрес у него ничего не значит. «С адресом» —
правилом воронки писем (`contacts.repository.has_address`): адрес есть в базе,
а не исход последнего поиска, — и «Написали» не больше «С адресом».

**Числа — этапов, которые видит спрашивающий** (`stages`, решение Anthony
10.10.2026, П2): без права «Продажи» письма и ответы продаж не входят ни в
сводку, ни в числа меню — считаются доноры и рекламодатели. С правом — как было.
Этапы — без умолчания (ревью продаж к #304): забытый вызов ловит mypy, а не
показывает продажи всем. Без права «Рекламодатели» так же нет Этапа 2: его писем, ответов,
решений и форм (`_stage_two`).
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import ColumnElement, and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.features.contacts import forms
from backend.features.contacts.repository import has_address
from backend.features.core.domain import (
    GONE_STATUSES,
    DonorStatus,
    MessageStatus,
    Stage,
    UsageProvider,
)
from backend.features.core.models.donor import DonorModel
from backend.features.core.models.outreach import CampaignModel, MessageModel
from backend.features.core.models.run import RunModel
from backend.features.crawl import niche
from backend.features.crawl import review as advertiser_review
from backend.features.donors import standing
from backend.features.donors.price_freshness import PriceState, price_is
from backend.features.letters.chain import FIRST_STEP
from backend.features.outreach.repository import OutreachRepository, ThreadMark
from backend.features.outreach.threads import ThreadState
from backend.features.replies import unbound
from backend.features.review.candidates import Decision
from backend.features.runs.ahrefs_cap import KeyCap, key_cap
from backend.features.runs.browse import RunBrowser, RunRow
from backend.features.runs.spending import SpendingRepository

#: Донор ответил человеком — в любом из состояний, куда ведёт ответ. Перезапрос цены
#: уходит только ответившему в его переписку (`letters/price_recheck.py`): ответ был.
_ANSWERED = frozenset(
    {
        ThreadState.REPLIED,
        ThreadState.NEEDS_REVIEW,
        ThreadState.PRICED,
        ThreadState.DECLINED,
        ThreadState.FREE,
        ThreadState.RECHECK,
    }
)

#: Диалог ждёт человека: разобрать цену, взять лида. То же множество, что у списка
#: «Диалогов» (`frontend/src/threads/useThreadList.ts`, `WAITS_FOR_PERSON`): число
#: у пункта меню и «Ждут человека: N» на экране диалогов — одно число.
WAITS_FOR_PERSON = frozenset(
    {ThreadState.NEEDS_REVIEW, ThreadState.LEAD, ThreadState.SALES_PENDING}
)


@dataclass(frozen=True, slots=True)
class DonorCounts:
    """Воронка: от проверенных доменов до доноров с ценой.

    `total`, `unchecked` и `suitable` — все записи `donors` (домены, за чьи
    метрики заплачено); `accepted` — доноры; всё ниже — среди доноров.
    """

    #: Проверено доменов: у каждого куплены метрики.
    total: int
    #: Метрик у домена не нашлось — не отсеян, его добирают позже.
    unchecked: int
    suitable: int
    #: Доноры — принятые человеком.
    accepted: int
    rejected: int
    #: Доноры с адресом в базе — правило списка доноров и ступени «с адресом» писем.
    with_email: int
    #: Доноры с формой вместо адреса — очередь «Формы» её условием (`forms.in_queue`):
    #: «с формой» и «Заполнить формы» показывали разные числа (проверка прода 10.10.2026).
    form_only: int
    #: Скольким донорам ушло хотя бы одно письмо.
    written: int
    #: Сколько доноров ответили человеком, а не автоответчиком.
    replied: int
    priced: int
    #: Цена не старше срока годности — по ней можно работать.
    priced_fresh: int


@dataclass(frozen=True, slots=True)
class Waiting:
    """Работа, которую без человека не сделает никто."""

    #: Доменов ждут решения в очередях прогонов (домен — один раз).
    review: int
    #: Прогоны, в очередях которых они ждут, новые первыми.
    review_runs: list[int]
    #: Ответов доноров, где цену подтверждает человек.
    prices: int
    #: Ответов рекламодателей, ещё не взятых в работу.
    leads: int
    #: Ждут рук на «Формах» — доноры и рекламодатели, если они видны: число меню.
    forms: int
    #: Ждут «пишем / не пишем» на экране «Рекламодатели» (`_stage_two`) — число меню.
    advertisers: int
    #: Из них — бизнесов ниши: на главной они названы, а не спрятаны в сумме.
    niche: int
    #: Из ждущих рук на «Формах» — рекламодателей (сверка ТЗ 11.10.2026): на главной
    #: они названы, а «и N с формой» воронки доноров — про доноров.
    advertiser_forms: int = 0


#: Этапа нет среди видимых: нули, а не ложные «доноров нет» — экран этих блоков не показывает.
NO_DONORS = DonorCounts(0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0)
NO_DECISIONS = standing.Waiting(0, [], 0)


@dataclass(frozen=True, slots=True)
class StageOneWork:
    """Числа Этапа 1 на главной: воронка, решения в очередях прогонов, формы доноров, последний
    прогон. По умолчанию — пусто: этапа нет среди видимых."""

    shown: bool = False
    donors: DonorCounts = NO_DONORS
    decisions: standing.Waiting = NO_DECISIONS
    forms: int = 0
    last_run: RunRow | None = None


@dataclass(frozen=True, slots=True)
class StageTwoWork:
    """Что ждёт человека на Этапе 2: решения на экране «Рекламодатели», из них бизнесов ниши,
    и формы рекламодателей."""

    decisions: int = 0
    niche: int = 0
    forms: int = 0


@dataclass(frozen=True, slots=True)
class LetterCounts:
    """Письма одного этапа."""

    queued: int
    #: Ушло всего, с отказами доставки.
    sent: int
    delivered: int
    bounced: int


@dataclass(frozen=True, slots=True)
class Wall:
    """Во что наш расход Ahrefs упрётся раньше и сколько до этого осталось — числами того же
    счётчика (проверка прода 10.11.2026). «Потрачено нами из капа» на главной читалось остатком
    «кап минус наше», а на «Расходе» осталось меньше: ключ общий с соседней системой, и её траты
    видны только в счётчике самого ключа. Поэтому остаток называется там, где он кончится раньше,
    и вместе со своим пределом: лимит ключа и пространства считает Ahrefs, наш кап — мы."""

    #: «cap», «key» или «workspace» — как `KeyCap.binding`.
    binding: str
    #: Осталось до упора — то же число, что «Осталось» на «Расходе» (`KeyCap.left`).
    left: int
    #: Предел того, во что упрёмся: наш кап, лимит ключа или лимит пространства.
    limit: int


def wall_of(cap: KeyCap) -> Wall | None:
    """Упор капа числами своего счётчика; кап неизвестен — `None`: упираться не во что."""
    binding = cap.binding
    if binding is None:
        return None
    limits = {"cap": cap.units_cap}
    if cap.key is not None:
        limits |= {"key": cap.key.quota.key_limit, "workspace": cap.key.quota.workspace_limit}
    limit = limits.get(binding)
    return None if limit is None else Wall(binding=binding, left=cap.left, limit=limit)


@dataclass(frozen=True, slots=True)
class Overview:
    donors: DonorCounts
    waiting: Waiting
    letters: dict[Stage, LetterCounts]
    #: Последний прогон — той же строкой, что в истории прогонов.
    last_run: RunRow | None
    #: Юниты Ahrefs, потраченные нами в цикле ключа, — по своей таблице: их полоса — против
    #: капа, а кап считает цикл ключа, а не месяц (16.10.2026).
    ahrefs_units: int
    #: Действующий кап — от ключа (`runs/ahrefs_cap.key_cap`); `None` — размер неизвестен.
    ahrefs_cap: int | None
    #: Во что упрёмся раньше и сколько до этого осталось (`Wall`); `None` — кап неизвестен или
    #: Этапа 1 нет среди видимых.
    ahrefs_wall: Wall | None
    #: С какого момента считается цикл и от ключа ли он: `False` — календарный месяц.
    ahrefs_since: datetime
    ahrefs_by_key: bool
    #: Выдача — с первого числа, как и прежде: её счёт месячный.
    serp_usd: Decimal
    #: Ответов, не привязанных ни к одному нашему письму, — тем же условием и тех же
    #: этапов, что у вкладки «Не привязаны» (`replies/unbound.py`). Не в «Ждут
    #: человека»: убрать такой ответ оттуда пока нечем, и плитка стояла бы
    #: янтарной вечно — с первого же ответа на пробное письмо.
    unbound_replies: int


@dataclass(frozen=True, slots=True)
class Work:
    """Числа у пунктов меню: сколько в разделе ждёт человека (аудит экранов 09.10.2026).

    Только «Ждут человека», без воронки, писем и расхода: меню спрашивает числа
    с каждого экрана раз в минуту, а сводку целиком — только «Обзор».
    """

    #: «Прогон» — доменов ждут решения в очередях прогонов («Рассмотреть домены»).
    run: int
    #: Переписок ждут человека (`WAITS_FOR_PERSON`) — у пункта своей части, этапом: «Диалоги
    #: с донорами», «Диалоги с рекламодателями» (23.10.2026) и «Диалоги продаж» (11.10.2026).
    #: Без права этапа у него ноль: этапа нет в `stages`.
    donor_threads: int
    advertiser_threads: int
    sales_threads: int
    forms: int
    #: «Рекламодатели» — ждут решения человека на их экране (`_stage_two`).
    advertisers: int


async def overview(
    session: AsyncSession,
    *,
    now: datetime | None = None,
    stages: Collection[Stage],
) -> Overview:
    """Собрать главную. Каждое число — правилом своего экрана; письма, диалоги и расход —
    только видимых этапов (`stages`)."""
    moment = now or datetime.now(UTC)
    # Все диалоги, состоянием по правилу списка (`threads.state_of`) — одним местом
    # правила, а не его копией в SQL: сумму в автоответе ищет питон. Из базы — только
    # то, что правило читает: статусы писем и поля ответов без текстов (аудит 10.10.2026).
    threads = await OutreachRepository(session).states(stages=stages)
    spending = await SpendingRepository(session).since_month_start(stages=stages, now=moment)
    # Полоса Ahrefs — против капа, и наш расход в ней — за тот же цикл ключа, что у капа.
    cap = await key_cap(session, now=moment)
    # Без права «Доноры» чисел Этапа 1 нет: `_stage_one` не зовёт их правила вовсе.
    one = await _stage_one(session, threads, stages, moment)
    two = await _stage_two(session, stages)
    return Overview(
        donors=one.donors,
        waiting=Waiting(
            review=one.decisions.domains,
            review_runs=one.decisions.runs,
            prices=_in_state(threads, ThreadState.NEEDS_REVIEW),
            leads=_in_state(threads, ThreadState.LEAD),
            forms=one.forms + two.forms,
            advertisers=two.decisions,
            niche=two.niche,
            advertiser_forms=two.forms,
        ),
        letters=await _letters(session, stages),
        last_run=one.last_run,
        ahrefs_units=cap.spent if one.shown else 0,
        ahrefs_cap=cap.units_cap if one.shown else None,
        ahrefs_wall=wall_of(cap) if one.shown else None,
        ahrefs_since=cap.cycle.start,
        ahrefs_by_key=cap.cycle.by_key,
        serp_usd=spending.amount_by_provider.get(UsageProvider.SERP, Decimal(0))
        if one.shown
        else Decimal(0),
        unbound_replies=await unbound.total(session, stages=stages),
    )


async def work(session: AsyncSession, *, stages: Collection[Stage]) -> Work:
    """Числа меню — теми же правилами, что «Ждут человека» на главной, и тех же этапов.
    Ждущие переписки — этапом, у пункта своей части: доноры, рекламодатели, продажи."""
    threads = await OutreachRepository(session).states(stages=stages)
    waiting = Counter(mark.stage for mark in threads if mark.state in WAITS_FOR_PERSON)
    two = await _stage_two(session, stages)
    seen = Stage.DONORS in stages
    return Work(
        run=(await standing.waiting(session)).domains if seen else 0,
        donor_threads=waiting[Stage.DONORS],
        advertiser_threads=waiting[Stage.ADVERTISERS],
        sales_threads=waiting[Stage.SALES],
        forms=(await forms.total(session) if seen else 0) + two.forms,
        advertisers=two.decisions,
    )


async def _stage_one(
    session: AsyncSession,
    threads: Sequence[ThreadMark],
    stages: Collection[Stage],
    now: datetime,
) -> StageOneWork:
    """Числа Этапа 1 на главной — пусто, если этапа нет среди видимых (`stages`): без права
    «Доноры» нет ни воронки, ни очередей прогонов, ни форм доноров, ни последнего прогона."""
    if Stage.DONORS not in stages:
        return StageOneWork()
    return StageOneWork(
        shown=True,
        donors=await _donors(session, threads, now),
        decisions=await standing.waiting(session),
        forms=await forms.total(session),
        last_run=await _last_run(session),
    )


async def _stage_two(session: AsyncSession, stages: Collection[Stage]) -> StageTwoWork:
    """Что ждёт человека на Этапе 2 — нули, если этапа нет среди видимых (`stages`): без права
    «Рекламодатели» его решений и форм нет ни в плитках, ни у пунктов меню.

    Решения — спорные кандидаты (`crawl/review.py`) и бизнесы ниши без решения, тем же числом,
    что «Ждут решения» в списке ниши (`crawl/niche.py`): ниша тоже ждёт «пишем / не
    пишем». До проверки прода 10.10.2026 меню и главная считали только спорных,
    без ждущих бизнесов ниши.
    """
    if Stage.ADVERTISERS not in stages:
        return StageTwoWork()
    in_niche = await niche.waiting(session)
    return StageTwoWork(
        decisions=await advertiser_review.waiting(session) + in_niche,
        niche=in_niche,
        forms=await forms.advertiser_total(session),
    )


async def _donors(
    session: AsyncSession, threads: Sequence[ThreadMark], now: datetime
) -> DonorCounts:
    donor = standing.is_donor()
    row = (
        await session.execute(
            select(
                func.count(DonorModel.id),
                _count(DonorModel.status == DonorStatus.UNCHECKED),
                _count(DonorModel.status == DonorStatus.SUITABLE),
                _count(donor),
                _count(DonorModel.review == Decision.REJECTED.value),
                _count(and_(donor, has_address(DonorModel.domain_id))),
                _count(forms.in_queue()),
                # «С ценой» и «свежих» — одним правилом с таблицей доноров (12.10.2026).
                _count(and_(donor, price_is(PriceState.PRICED, now))),
                _count(and_(donor, price_is(PriceState.FRESH, now))),
            )
        )
    ).one()
    total, unchecked, suitable, accepted, rejected, email, form, priced, fresh = row
    donors = set((await session.execute(select(DonorModel.domain_id).where(donor))).scalars().all())
    return DonorCounts(
        total=int(total),
        unchecked=int(unchecked),
        suitable=int(suitable),
        accepted=int(accepted),
        rejected=int(rejected),
        with_email=int(email),
        form_only=int(form),
        written=await _written(session),
        replied=len(
            {
                mark.domain_id
                for mark in threads
                if mark.stage is Stage.DONORS
                and mark.state in _ANSWERED
                and mark.domain_id in donors
            }
        ),
        priced=int(priced),
        priced_fresh=int(fresh),
    )


def _count(condition: ColumnElement[bool]) -> ColumnElement[int]:
    """Счёт строк по условию внутри одного запроса."""
    return func.count().filter(condition)


def _in_state(threads: Sequence[ThreadMark], state: ThreadState) -> int:
    return sum(1 for mark in threads if mark.state is state)


async def _written(session: AsyncSession) -> int:
    """Скольким донорам ушло письмо — по письмам, а не по диалогам: диалог
    заводится на адрес, и у донора их бывает несколько. Среди доноров:
    домен, решение по которому сменилось, из воронки выходит целиком."""
    return int(
        await session.scalar(
            select(func.count(func.distinct(MessageModel.domain_id)))
            .join(CampaignModel, CampaignModel.id == MessageModel.campaign_id)
            .join(DonorModel, DonorModel.domain_id == MessageModel.domain_id)
            .where(CampaignModel.stage == Stage.DONORS, MessageModel.status.in_(GONE_STATUSES))
            .where(standing.is_donor())
        )
        or 0
    )


async def _letters(session: AsyncSession, stages: Collection[Stage]) -> dict[Stage, LetterCounts]:
    """Письма по видимым этапам. «В очереди» — первые письма, как на экране писем,
    куда ведёт число: добивка и ответ ждут своим путём (`letters/mailbox.py`),
    и с ними главная разошлась бы с экраном. Этапа, которого спрашивающий не видит,
    в ответе нет вовсе, а не нулями: нули читались бы как «писем продаж нет»."""
    rows = await session.execute(
        select(CampaignModel.stage, MessageModel.status, func.count())
        .join(CampaignModel, CampaignModel.id == MessageModel.campaign_id)
        .where(or_(MessageModel.status != MessageStatus.QUEUED, MessageModel.step == FIRST_STEP))
        .where(CampaignModel.stage.in_(stages))
        .group_by(CampaignModel.stage, MessageModel.status)
    )
    by_stage: dict[Stage, dict[MessageStatus, int]] = {
        stage: {} for stage in Stage if stage in stages
    }
    for stage, status, count in rows.tuples().all():
        by_stage[stage][status] = int(count)
    return {
        stage: LetterCounts(
            queued=counts.get(MessageStatus.QUEUED, 0),
            sent=sum(counts.get(status, 0) for status in GONE_STATUSES),
            delivered=counts.get(MessageStatus.DELIVERED, 0),
            bounced=counts.get(MessageStatus.BOUNCED, 0),
        )
        for stage, counts in by_stage.items()
    }


async def _last_run(session: AsyncSession) -> RunRow | None:
    """Последний прогон — строкой истории, а не своей выборкой: числа
    у него на главной обязаны совпадать с таблицей прогонов."""
    run_id = await session.scalar(select(RunModel.id).order_by(RunModel.id.desc()).limit(1))
    return None if run_id is None else await RunBrowser(session).one(run_id)
