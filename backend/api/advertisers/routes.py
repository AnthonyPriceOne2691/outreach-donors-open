"""Экран ручной проверки кандидатов в рекламодатели.

**Без этого экрана допуск по доле ложных не держится.**
Скоринг выносит вердикт по пяти признакам, два из которых выведены
из замера на одной нише; пограничные случаи должен смотреть человек,
а не порог. До экрана ту же работу делала консоль — и делала тем же
кодом, порядок живёт в `features/crawl/review.py`.

**Смотреть — под правом `view`, решать — под `prices`.** Право выбрано
не по названию, а по смыслу: `prices` — это уже право «человек
поправляет то, что решила машина», ровно тот же класс действия. Если
окажется, что решать кандидатов должен кто-то другой, меняется одна
строка здесь.

**Решение пишется в журнал.** «Откуда у нас этот адресат» спросит либо
сам адресат, либо юрист.

**«Перевести в рекламодатели» и поиск им адресов** (06.10.2026) — раньше
только консоль (`outreach advertisers-promote --contacts`). Перевод — тот же
`crawl/promote.py`, внутри запроса: это доли секунды и ни копейки. Поиск
адресов ставится им сам, как у принятых доноров Этапа 1: человек, сказавший
«переводим», собирается им писать. Поиск — задачей: лестница доходит до
платной ступени и идёт минутами. Право на оба — `run`: тратятся деньги.
Бизнесу ниши поиск ставит само «пишем» (29.10.2026, `_search_after_yes`) — тоже
только у решившего с правом `run`.

**«Переобойти спорные»** (06.11.2026) — кнопкой, раньше только консоль: `judge_pass.py`.
**«Применить советы судьи»** (11.11.2026) — полосами, с планом и откатом партии: `judge_apply.py`;
то же само каждую ночь по включённым полосам — `judge_night.py`. «Перевести», «Собрать очередь» и
«Отправить очередь» с «дальше — сама» раз в сутки сам делает автокруг, если его включили
(17.11.2026, `auto_round.py`): эти кнопки остаются ручным запуском.

**Весь раздел — под правом «Рекламодатели»** (решение 02.11.2026): условие стоит на
роутере (`stage_access.STAGE_TWO`) и держит и подключённые к нему отчёты, панель и формы.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from redis.exceptions import RedisError
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.advertisers import (
    auto_round,
    forms,
    judge_apply,
    judge_night,
    judge_pass,
    panel,
    reports,
)
from backend.api.advertisers.schemas import (
    CandidateCard,
    CandidatesView,
    DecisionBody,
    NicheCard,
    NicheCollected,
    NicheDecision,
    NicheView,
    PromoteResult,
    PromotionView,
    QueueFacetsView,
    ReviewQuery,
    ScoringCheckView,
)
from backend.api.contacts import budget
from backend.api.contacts.schemas import (
    SEARCH_ALL_MAX,
    ContactsBudget,
    ContactsQueued,
    ContactsState,
    SearchBody,
)
from backend.api.contacts.search_state import search_state
from backend.api.deps import actor, db_session, needs
from backend.api.stage_access import STAGE_TWO
from backend.features.access.permissions import has_permission
from backend.features.access.repository import AccessRepository
from backend.features.core.domain import AuditAction, Permission, Stage
from backend.features.core.models.access import UserModel
from backend.features.crawl import accuracy, judge_advice, niche, promote, review
from backend.features.crawl.contacts import AdvertiserContactRepository
from backend.shared.queue import (
    ADVERTISER_CONTACTS_JOB_KEY,
    CONTACTS_JOB,
    CONTACTS_QUEUE_NAME,
    contacts_job_id,
    contacts_job_timeout,
    contacts_queue,
    job_alive,
    remember_contacts_job,
    with_retries,
    workers_alive,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/advertisers", tags=["рекламодатели"], dependencies=[STAGE_TWO])

_viewer = Depends(needs(Permission.VIEW))
_reviewer = Depends(needs(Permission.PRICES))
_runner = Depends(needs(Permission.RUN))

#: Потолок прохода, который ставит сам сервис — после перевода и «пишем» (`_search_soft`).
#: Кнопка «найти» берёт всех ждущих — до `SEARCH_ALL_MAX` (25.11.2026: нажатие брало сотню,
#: а ждущих адреса бывает больше).
SEARCH_MAX = 1000


@router.get("", response_model=CandidatesView, summary="Очередь ручной проверки")
async def queue(
    query: Annotated[ReviewQuery, Query()],
    _: UserModel = _viewer,
    session: AsyncSession = Depends(db_session),
) -> CandidatesView:
    """Кандидаты, которых смотрит человек: спорные — решить, «куплено» — проверить перед
    письмом и снять ложного. Страницей, с фильтрами под колонками «Балл» и «За что»; страница
    за концом — пустая, а не отказ: число страниц экран узнаёт по `total`."""
    if query.verdict not in review.REVIEWED:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "Списком смотрят спорных (pending) и «куплено» (bought): «мимо» и «кому не пишем» "
            "видны числами в шапке",
        )
    # Случайная выборка — вперемешку с сильными (`crawl/sample.py`): по ней одной считается
    # доля ложных, и решать её нужно не после сильных, а среди них.
    found = await review.queue(
        session,
        page=query.page,
        limit=query.limit,
        include_decided=query.include_decided,
        verdict=query.verdict,
        chosen=query.chosen(),
    )
    dates = await review.article_dates(session, found.rows)
    # Совет судьи — только под решением человека (`crawl/judge_advice.py`).
    advice = await judge_advice.after_decision(session, found.rows)
    return CandidatesView(
        rows=[
            CandidateCard.of(row, published=dates.get(row.id), judge=advice.get(row.id))
            for row in found.rows
        ],
        total=found.total,
        page=query.page,
        limit=query.limit,
        facets=QueueFacetsView.of(found.facets),
        waiting=await review.waiting(session),
        judged=await review.judged(session),
        counts=await review.counts(session),
        scoring=ScoringCheckView.of(await accuracy.scoring_check(session)),
    )


@router.post("/{candidate_id}/decide", response_model=CandidateCard, summary="Решение человека")
async def decide(
    candidate_id: int,
    body: DecisionBody,
    author: UserModel = _reviewer,
    session: AsyncSession = Depends(db_session),
) -> CandidateCard:
    """Подтвердить кандидата или отклонить.

    Балл скоринга при этом не меняется: по расхождению между ним
    и решением человека и считается, как часто скоринг ошибается.
    «Не пишем» снимает рекламодателя и его письма, если других подходящих
    кандидатов у домена нет (`promote.withdraw`), — это уходит в журнал.
    """
    try:
        decided = await review.decide(
            session, candidate_id, confirmed=body.confirmed, by=author.email, force=body.force
        )
    except review.UnknownCandidateError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    except review.AlreadyDecidedError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc

    row = decided.candidate
    await AccessRepository(session).record(
        AuditAction.ADVERTISER_REVIEWED,
        author_id=author.id,
        target=f"candidate:{candidate_id}",
        details={
            "донор": row.donor_host,
            "рекламодатель": row.target_root,
            "решение": "пишем" if row.confirmed else "не пишем",
            "балл скоринга": row.points,
            **decided.withdrawn.as_details(),
            **({"переписка идёт": True} if decided.answered else {}),
        },
    )
    await session.commit()
    said = (await judge_advice.after_decision(session, [row])).get(row.id)
    return CandidateCard.of(row, judge=said).model_copy(update={"warning": decided.warning})


@router.get("/promotion", response_model=PromotionView, summary="Сколько переводить")
async def promotion(
    _: UserModel = _viewer,
    session: AsyncSession = Depends(db_session),
) -> PromotionView:
    """Сколько доменов к переводу, сколько из них новых и сколько уже с адресом."""
    found = await promote.standing(session)
    return PromotionView(
        ready=found.ready,
        fresh=found.fresh,
        advertisers=found.advertisers,
        with_address=found.with_address,
        waiting_dr=found.waiting_dr,
    )


@router.post("/promote", response_model=PromoteResult, summary="Перевести в рекламодатели")
async def promote_candidates(
    author: UserModel = _runner,
    session: AsyncSession = Depends(db_session),
) -> PromoteResult:
    """Перевести «куплено» и «пишем» в рекламодатели и поставить поиск адресов."""
    report = await promote.promote(session)
    await AccessRepository(session).record(
        AuditAction.ADVERTISER_REVIEWED,
        author_id=author.id,
        target="advertisers:promote",
        details={"действие": "перевод в рекламодатели", **report.as_dict()},
    )
    await session.commit()
    pending = await AdvertiserContactRepository(session).pending_count()
    # Очередь — в пуле потоков: клиент Redis синхронный, а процесс API один (аудит 10.10.2026).
    job_id = await asyncio.to_thread(_search_soft, pending, "переведены") if pending > 0 else None
    logger.info(
        "рекламодатели: %s перевёл — заведено %s, ждут адреса %s",
        author.email,
        report.promoted,
        pending,
    )
    return PromoteResult(
        report=report.as_dict(), fresh=report.hosts, pending=pending, contacts_job_id=job_id
    )


@router.get("/contacts", response_model=ContactsState, summary="Поиск адресов рекламодателям")
async def contacts_state(
    audience: Literal["links", "niche"] | None = None,
    _: UserModel = _viewer,
    session: AsyncSession = Depends(db_session),
) -> ContactsState:
    """Сколько рекламодателей ждёт адреса и идёт ли поиск — как у доноров.

    `audience` — ждущие своей вкладки писем (29.10.2026): «По найденной ссылке» (`links`) и
    «Бизнесам ниши» (`niche`) считают своих, иначе число строки разошлось бы с воронкой той же
    вкладки. Без него — все, как в «К письму». Задача поиска одна на всех: «идёт поиск», отчёт
    прохода и «найти» — общие."""
    niche = None if audience is None else audience == "niche"
    pending = await AdvertiserContactRepository(session).pending_count(niche=niche)
    return await asyncio.to_thread(_queue_state, pending)


def _queue_state(pending: int) -> ContactsState:
    """Что говорит очередь — в пуле потоков, как постановка поиска."""
    return search_state(
        pending,
        contacts_job_id(key=ADVERTISER_CONTACTS_JOB_KEY),
        workers_alive(queue=CONTACTS_QUEUE_NAME),
    )


@router.get(
    "/contacts/budget", response_model=ContactsBudget, summary="Хватит ли кредитов на поиск"
)
async def contacts_budget(
    sites: int | None = Query(default=None, ge=1, le=SEARCH_ALL_MAX),
    _: UserModel = _runner,
    session: AsyncSession = Depends(db_session),
) -> ContactsBudget:
    """Смета поиска адресов по кредитам Hunter — до нажатия «найти» (`api/contacts/budget.py`);
    без числа — всем ждущим."""
    pending = await AdvertiserContactRepository(session).pending_count()
    return await budget.estimate(session, sites if sites is not None else pending)


@router.post("/contacts", response_model=ContactsQueued, summary="Найти адреса рекламодателям")
async def search_contacts(
    body: SearchBody,
    author: UserModel = _runner,
    session: AsyncSession = Depends(db_session),
) -> ContactsQueued:
    """Поставить поиск адресов тем рекламодателям, кому он нужен: кнопка просит всех ждущих, и
    проход берёт их всех — до `SEARCH_ALL_MAX`, а не до потолка прохода, который ставит сервис.
    Кредитов Hunter не хватает — отказ 409 словами, скольким сайтам хватит. Задача берёт столько
    сайтов, сколько проверено по кредитам, — и потолок времени по ним же."""
    pending = await AdvertiserContactRepository(session).pending_count()
    sites = min(body.limit, pending)
    await budget.checked(session, sites)
    job_id = await asyncio.to_thread(_search, sites, ceiling=SEARCH_ALL_MAX)
    logger.info("рекламодатели: %s поставил поиск адресов, ждут %s", author.email, pending)
    return ContactsQueued(job_id=job_id, pending=pending)


def _search_soft(limit: int, done: str) -> str | None:
    """Поиск после перевода или «пишем». Очередь не ответила — записанное всё равно записано.

    Ответить отказом значило бы сказать «не перевели» («не решили») о записанном. Строка
    «ждут адреса · найти» на экране остаётся — поиск ставится ею, когда очередь вернётся.
    """
    try:
        return _search(limit)
    except RedisError as exc:
        logger.warning("рекламодатели: %s, поиск адресов не поставлен — %s", done, exc)
        return None


def _search(limit: int, *, ceiling: int = SEARCH_MAX) -> str:
    """Поиск адресов рекламодателям — задача поиска доноров по своей очереди.

    Идущий поиск не дублируется: второй проход по тем же доменам заплатил
    бы платной ступени дважды (нажали «Перевести» второй раз, пока ищет).
    Потолок задачи — по числу сайтов прохода (`contacts_job_timeout`).
    """
    running = contacts_job_id(key=ADVERTISER_CONTACTS_JOB_KEY)
    if running is not None and job_alive(running) is True:
        logger.info("рекламодатели: поиск адресов уже идёт (%s) — второй не ставим", running)
        return running
    taken = min(limit, ceiling)
    job = contacts_queue().enqueue(
        CONTACTS_JOB,
        taken,
        False,  # браузер: секунды на страницу, у рекламодателей не нужен
        False,  # платная ступень — последней, как у доноров
        None,  # не один донор, а вся очередь
        Stage.ADVERTISERS.value,
        job_timeout=contacts_job_timeout(taken),
        **with_retries(),
    )
    job_id = str(job.id)
    remember_contacts_job(job_id, key=ADVERTISER_CONTACTS_JOB_KEY)
    return job_id


# --- бизнесы ниши из выдачи прогона (`crawl/niche.py`) ---


@router.get("/niche", response_model=NicheView, summary="Бизнесы ниши из выдачи, по странице")
async def niche_queue(
    include_decided: bool = Query(
        default=False, description="показывать и те, по которым решение уже принято"
    ),
    page: int = Query(default=1, ge=1, le=1_000_000, description="страница, с единицы"),
    limit: int = Query(
        default=niche.PAGE_SIZE, ge=1, le=niche.MAX_PAGE_SIZE, description="бизнесов на странице"
    ),
    _: UserModel = _viewer,
    session: AsyncSession = Depends(db_session),
) -> NicheView:
    """Сайты, которые сами продают в нише прогона: кандидаты в рекламодатели, по странице.

    Страница — номером, как у очереди форм: экран держит номер в адресе, а размер
    страницы называет сервер. До 10.10.2026 приходили первые полсотни одним списком —
    простыня «пишем / не пишем», а пятьдесят первый бизнес был недостижим.
    """
    rows = await niche.listed(session, include_decided=include_decided, page=page, size=limit)
    return NicheView(
        rows=[NicheCard.of(row) for row in rows],
        waiting=await niche.waiting(session),
        total=await niche.total(session, include_decided=include_decided),
        page=page,
        limit=limit,
    )


@router.post(
    "/niche/{advertiser_id}/decide", response_model=NicheCard, summary="Решение по бизнесу ниши"
)
async def niche_decide(
    advertiser_id: int,
    body: NicheDecision,
    author: UserModel = _reviewer,
    session: AsyncSession = Depends(db_session),
) -> NicheCard:
    """«Пишем» открывает письмо и ставит поиск адреса (`_search_after_yes`); «не пишем»
    запоминается и снимает собранные ему письма — из очереди и со сроков добивок."""
    decided = await niche.decide(session, advertiser_id, write=body.write, by=author.email)
    row = await niche.row_of(session, advertiser_id)
    await AccessRepository(session).record(
        AuditAction.ADVERTISER_REVIEWED,
        author_id=author.id,
        target=f"advertiser:{advertiser_id}",
        details={
            "рекламодатель": row.host,
            "источник": f"выдача прогона №{row.run_id}",
            "решение": "пишем" if body.write else "не пишем",
            **({"снято писем": decided.stopped} if decided.stopped else {}),
        },
    )
    await session.commit()
    if body.write and has_permission(actor(author), Permission.RUN):
        await _search_after_yes(session)
    return NicheCard.of(row)


async def _search_after_yes(session: AsyncSession) -> None:
    """«Пишем» у бизнеса ниши — поиск адреса сам (Anthony 29.10.2026; до того
    адреса после «пишем» никто не искал, а экран писем обещал
    «ищется сам»).

    Только у решившего с правом `run`: поиск тратит платную ступень, а решать бизнес ниши может и
    право «цены»; без `run` бизнес ждёт строки «ждут адреса · найти». Решения идут пачкой, а задача
    поиска одна (`_search`): идёт — новый «пишем» её не ставит, его берёт добор той же задачи
    (`crawl/address_search.py`). Ждущих нет (адрес у домена уже был) — задача не ставится."""
    if await AdvertiserContactRepository(session).pending_count() > 0:
        await asyncio.to_thread(_search_soft, SEARCH_MAX, "решение «пишем» записано")


@router.post(
    "/niche/collect", response_model=NicheCollected, summary="Собрать бизнесы ниши из прогона"
)
async def niche_collect(
    run_id: int = Query(ge=1, description="номер прогона"),
    _: UserModel = _reviewer,
    session: AsyncSession = Depends(db_session),
) -> NicheCollected:
    """Для прогонов, прошедших до сбора: вердикты судьи уже оплачены."""
    report = await niche.collect(session, run_id)
    await session.commit()
    return NicheCollected(run_id=report.run_id, found=report.found, added=report.added)


# --- список рекламодателей, отчёты (`reports.py`), ручная очередь форм (`forms.py`), переобход
# спорных (`judge_pass.py`), применение советов судьи кнопкой и ночью (`judge_apply.py`,
# `judge_night.py`) и автокруг — перевод, адреса, сборка и отправка без кнопок (`auto_round.py`) —
# тем же префиксом ---

router.include_router(reports.router)
router.include_router(judge_pass.router)
router.include_router(judge_apply.router)
router.include_router(judge_night.router)
router.include_router(auto_round.router)
router.include_router(panel.router)
router.include_router(forms.router)
