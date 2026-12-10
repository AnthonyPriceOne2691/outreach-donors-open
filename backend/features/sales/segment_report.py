"""Отчёт прогона гипотезы и решение человека по «на проверку».

**Числа полос читаются из кандидатов, а не из итога задачи**: решение человека, продолжение
прогона и очистка лидов меняют их после задачи, и отчёт показывает, что есть сейчас:
сколько сайтов нашла выдача, принято, на проверку, судья отказал бы, отсечено — с причинами
словами, — без адреса и сколько лидов заведено (и что с ними сделала очистка). Расход и итог этапов —
из строки прогона (`report`).

**Человек решает «на проверку» и, если хочет, «судья отказал бы»** (полосы ожидания человека —
`AWAITS_HUMAN`): принять — сайт идёт к поиску адреса продолжением прогона; отказать — отсечён. Из
«судья отказал бы» лид — только так: заводятся лиды только принятых. Решение ложится на кандидата
с именем и временем, а вердикт судьи остаётся рядом — по их расхождению меряется судья; в журнал —
и полоса, из которой решили (`Decision.was`). Слова, время и решавшего судьи решение не трогает —
они в своих колонках (`judge_reason`, `judged_at`, `judged_by`); у сайта, судимого до них, решение
сначала переносит туда причину, время и «кто решил» судьи (`_keep_judge`), потом пишет своё. То же
решение второй раз (двойной клик, повтор запроса) — не отказ и не вторая запись журнала: сайт уже
там, куда его просят (`Decision.repeated`); противоположное по решённому — по-прежнему отказ
словами. Вернуть решение — отменой (`segment_undo.py`), пока из сайта не заведён лид. Сайт прогона
плана работ — и «найдено» его гипотезы плана заново, в той же транзакции (`plan_found.recount`):
экран плана не ждёт прохода конвейера.

**Сайты по ключу** — сколько новых для гипотезы сайтов принёс каждый ключ и сколько из них
принято (`KeySites`): по ним видно, что почти повторы общего ключа почти ничего не добавили. Тем же
счётом конвейер плана работ ставит первыми ключи, чья страница 1 дала принятые (`plan_waves`).

**Ход прогона** — запись прохода и живое «сделано» судьи и адресов из кандидатов
(`segment_progress.live`); плитки сходятся и во время судьи: «ещё не судили» — своим числом.

**«Ждут адреса» — тем же условием, что у прохода** (раньше счёт брал лишь
не искавшиеся, и сайт с наступившим сроком повтора кнопки не получал): поиск адреса — не
искавшиеся и с наступившим сроком (`segment_queue.due_now`: срок не раньше
`SALES_SEGMENT_AGAIN_MIN`), лид из адреса, что уже есть на домене, — условием этапа лидов
(`segment_leads.lead_ready`). «Без адреса — почему» — по исходу поиска, как и было. Что ждёт
повтора и когда — строками ожидания, а что возьмёт «Повторить сейчас» и до скольких платных
запросов — предложениями повтора, тем же условием, что у прохода (`segment_waits.py`).

**Списка сайтов в отчёте нет** — только числа: отчёт опрашивается раз в три секунды, пока прогон
идёт, а сайты по одному (и «на проверку» тоже) отдаёт список сайтов прогона страницами
(`segment_sites.py`), и экран спрашивает его, только когда список открыт.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import ColumnElement, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.features.sales import company_hold, segment_progress
from backend.features.sales.models import LeadStatus, SalesHypothesisModel, SalesLeadModel
from backend.features.sales.plan_found import recount
from backend.features.sales.segment_leads import lead_ready
from backend.features.sales.segment_models import (
    AWAITS_HUMAN,
    Decider,
    Lane,
    SalesSegmentCandidateModel,
    SalesSegmentRunModel,
)
from backend.features.sales.segment_queue import SegmentContactQueue
from backend.features.sales.segment_sites import address_words
from backend.features.sales.segment_waits import Offer, Wait, run_offers, run_waits
from backend.features.sales.verifier import live

Candidate = SalesSegmentCandidateModel
#: Причин отсева в отчёте — частые первыми.
TOP_REASONS = 12


class DecisionRefusedError(ValueError):
    """Решение не ложится: сайт не ждёт человека. Текст — почему."""


class UnknownCandidateError(LookupError):
    """Кандидата нет."""


@dataclass(frozen=True, slots=True)
class Decision:
    """Решение человека: кандидат после него и было ли оно повтором уже записанного."""

    candidate: SalesSegmentCandidateModel
    #: Сайт уже решён человеком так же — запись не менялась, журналу писать нечего.
    repeated: bool = False
    #: Полоса, из которой решили: «на проверке» или «судья отказал бы» — в журнал рядом с решением.
    was: str | None = None


@dataclass(frozen=True, slots=True)
class KeySites:
    """Сайты прогона по ключу: новые для гипотезы и сколько из них принято. Сайт, который нашли
    несколько ключей, засчитан первому из них по списку (`Candidate.keyword`)."""

    sites: int
    accepted: int


@dataclass(slots=True)
class RunView:
    """Прогон глазами экрана."""

    run: SalesSegmentRunModel
    hypothesis: str
    lanes: dict[str, int] = field(default_factory=dict)
    #: Причина отсева словами → сколько; частые первыми.
    rejected: list[tuple[str, int]] = field(default_factory=list)
    #: Принятые без лида после поиска: почему словами → сколько.
    no_address: list[tuple[str, int]] = field(default_factory=list)
    #: Принятые, которых возьмёт проход: поиск адреса сейчас и лид из готового адреса.
    waiting_address: int = 0
    #: Что ждёт повтора — адреса и очистка: словами, сроком и берёт ли строку кнопка повтора.
    waits: list[Wait] = field(default_factory=list)
    #: «Повторить сейчас» у групп: скольких возьмёт и до скольких платных запросов Hunter.
    offers: list[Offer] = field(default_factory=list)
    #: Лидов из прогона и что с ними сделала очистка: состояние → сколько.
    leads: dict[str, int] = field(default_factory=dict)
    #: Отсеянные очисткой лиды: код причины → сколько.
    lead_reasons: dict[str, int] = field(default_factory=dict)
    #: Модель не ответила — сейчас, по кандидатам.
    unanswered: int = 0
    #: Ход прохода (`segment_progress.live`); пусто — записи хода нет.
    progress: dict[str, Any] | None = None
    #: Ход повтора (`segment_progress.AGAIN_KEY`); пусто — повтор не идёт.
    again: dict[str, Any] | None = None
    #: Сайты по ключу — сколько принёс каждый (`KeySites`); ключа без сайтов здесь нет.
    keyword_sites: dict[str, KeySites] = field(default_factory=dict)


async def keyword_sites(session: AsyncSession, where: ColumnElement[bool]) -> dict[str, KeySites]:
    """Сайты по ключу у кандидатов под условием `where` (`KeySites`): отчёт прогона берёт свой
    прогон, конвейер плана — прогоны страницы 1 гипотезы плана на рынке. Ключ — как его назвала
    выдача (`Candidate.keyword`)."""
    accepted = func.count().filter(Candidate.lane == Lane.ACCEPT)
    rows = await session.execute(
        select(Candidate.keyword, func.count(), accepted).where(where).group_by(Candidate.keyword)
    )
    return {
        keyword: KeySites(sites, taken)
        for keyword, sites, taken in rows.tuples().all()
        if keyword is not None
    }


async def _lanes(session: AsyncSession, run_id: int) -> dict[str, int]:
    rows = await session.execute(
        select(Candidate.lane, func.count())
        .where(Candidate.run_id == run_id)
        .group_by(Candidate.lane)
    )
    found = {lane.value: 0 for lane in Lane}
    found.update(dict(rows.tuples().all()))
    return found


async def _rejected(session: AsyncSession, run_id: int) -> list[tuple[str, int]]:
    rows = await session.execute(
        select(Candidate.reason, func.count())
        .where(Candidate.run_id == run_id, Candidate.lane == Lane.REJECT)
        .group_by(Candidate.reason)
        .order_by(func.count().desc(), Candidate.reason)
        .limit(TOP_REASONS)
    )
    return [(reason or "причина не записана", count) for reason, count in rows.tuples().all()]


async def _addresses(session: AsyncSession, run_id: int) -> tuple[list[tuple[str, int]], int]:
    """Принятые без лида: почему нет адреса после поиска — и сколько возьмёт проход тем же
    условием, что у него: поиск сейчас — не искавшиеся и с наступившим сроком повтора
    (`segment_queue`), и лид из адреса, что уже есть на домене (`segment_leads.lead_ready`).
    Сайт, чью компанию держит живой лид продаж, адрес не ищет и поиска не ждёт: итог — словами
    `company_hold`."""
    rows = await session.execute(
        select(Candidate.contact_status, func.count())
        .where(
            Candidate.run_id == run_id,
            Candidate.lane == Lane.ACCEPT,
            Candidate.lead_id.is_(None),
            Candidate.contact_status.is_not(None),
            ~company_hold.held(Candidate.domain_id),
        )
        .group_by(Candidate.contact_status)
    )
    words = await company_hold.held_in_run(session, run_id)
    for status, count in rows.tuples().all():
        if status is not None:  # исход есть у каждого, кого поиск видел (условие выборки)
            # Слова — одним правилом с итогом сайта в списке сайтов прогона.
            words[address_words(status)] += count
    searched = await SegmentContactQueue(session, run_id).pending_count()
    ready = await session.scalar(select(func.count(Candidate.id)).where(lead_ready(run_id)))
    return words.most_common(), searched + int(ready or 0)


async def _leads(session: AsyncSession, run_id: int) -> tuple[dict[str, int], dict[str, int]]:
    rows = await session.execute(
        select(SalesLeadModel.status, SalesLeadModel.rejection_reason, func.count())
        .join(Candidate, Candidate.lead_id == SalesLeadModel.id)
        .where(Candidate.run_id == run_id)
        .group_by(SalesLeadModel.status, SalesLeadModel.rejection_reason)
    )
    states: Counter[str] = Counter({status.value: 0 for status in LeadStatus})
    reasons: Counter[str] = Counter()
    for status, reason, count in rows.tuples().all():
        states[status.value] += count
        if status is LeadStatus.REJECTED and reason:
            reasons[reason] += count
    return dict(states), dict(reasons)


async def run_view(session: AsyncSession, run_id: int) -> RunView | None:
    """Отчёт прогона; `None` — прогона нет."""
    run = await session.get(SalesSegmentRunModel, run_id)
    if run is None:
        return None
    hypothesis = await session.get(SalesHypothesisModel, run.hypothesis_id)
    view = RunView(run, hypothesis.name if hypothesis is not None else f"№{run.hypothesis_id}")
    view.lanes = await _lanes(session, run_id)
    view.rejected = await _rejected(session, run_id)
    view.no_address, view.waiting_address = await _addresses(session, run_id)
    now, real = datetime.now(UTC), live()
    view.waits = await run_waits(session, run, real=real, now=now)
    view.offers = await run_offers(session, run, real=real, now=now)
    view.leads, view.lead_reasons = await _leads(session, run_id)
    view.unanswered = int(
        await session.scalar(
            select(func.count()).where(
                Candidate.run_id == run_id,
                Candidate.unanswered.is_(True),
                Candidate.lane == Lane.REVIEW,
            )
        )
        or 0
    )
    view.progress = await segment_progress.live(session, run)
    view.again = await segment_progress.live(session, run, key=segment_progress.AGAIN_KEY)
    view.keyword_sites = await keyword_sites(session, Candidate.run_id == run_id)
    return view


async def runs_of(
    session: AsyncSession, hypothesis_id: int, *, limit: int = 20
) -> list[SalesSegmentRunModel]:
    """Прогоны гипотезы — новые первыми."""
    rows = await session.scalars(
        select(SalesSegmentRunModel)
        .where(SalesSegmentRunModel.hypothesis_id == hypothesis_id)
        .order_by(SalesSegmentRunModel.id.desc())
        .limit(limit)
    )
    return list(rows.all())


def _keep_judge(candidate: Candidate) -> None:
    """Слова, время и решавший судьи — в его колонки, если их положил проход до этих колонок (все
    три пусты): решение затрёт причину, время и «кто решил» своими, а «Судья: …» и отмена читают их
    оттуда (`segment_undo`). Последним решал человек — переносить нечего: его слова — не слова
    судьи."""
    judge = (candidate.judge_reason, candidate.judged_at, candidate.judged_by)
    if any(column is not None for column in judge) or candidate.decided_by == Decider.HUMAN:
        return
    candidate.judge_reason = candidate.reason
    candidate.judged_at = candidate.decided_at
    candidate.judged_by = candidate.decided_by


def _settled(candidate: Candidate, lane: Lane) -> Decision:
    """Сайт уже не ждёт человека: тот же ответ человека — повтор, иначе — отказ словами."""
    if candidate.lane == lane and candidate.decided_by == Decider.HUMAN:
        return Decision(candidate, repeated=True)
    raise DecisionRefusedError(
        f"сайт не ждёт решения: он уже «{LANE_WORDS.get(candidate.lane, candidate.lane)}» — "
        "обновите отчёт прогона"
    )


async def decide(
    session: AsyncSession,
    candidate_id: int,
    *,
    accept: bool,
    author: str,
    now: datetime | None = None,
) -> Decision:
    """Решение человека по «на проверку» или «судья отказал бы» (`AWAITS_HUMAN`); сайт прогона
    плана — и «найдено» его гипотезы плана заново (`plan_found.recount`). Коммит — за вызывающим.

    Тот же ответ по сайту, уже решённому человеком так же, — повтор (`repeated`): двойной
    клик по «Принять» отвечал 409, хотя сайт и так принят. Противоположный — отказ словами:
    решение человека второе нажатие не переворачивает."""
    candidate = await session.get(Candidate, candidate_id, with_for_update=True)
    if candidate is None:
        raise UnknownCandidateError(f"сайта сбора №{candidate_id} нет — обновите отчёт прогона")
    lane = Lane.ACCEPT if accept else Lane.REJECT
    if candidate.lane not in AWAITS_HUMAN:
        return _settled(candidate, lane)
    was = candidate.lane
    _keep_judge(candidate)
    candidate.lane = lane
    candidate.reason = "принял человек" if accept else "отказал человек"
    candidate.decided_by = Decider.HUMAN
    candidate.decided_at = now or datetime.now(UTC)
    candidate.decided_by_user = author
    await recount(session, candidate.run_id)
    return Decision(candidate, was=was)


#: Полоса словами — для отказов и экрана.
LANE_WORDS: dict[str, str] = {
    Lane.PENDING: "ещё не судили",
    Lane.ACCEPT: "принят",
    Lane.REVIEW: "на проверке",
    Lane.WOULD_REJECT: "судья отказал бы",
    Lane.REJECT: "отсечён",
}


def summary(view: RunView) -> dict[str, Any]:
    """Главные числа одной строкой отчёта — для журнала и итога задачи. Сайтов — сумма
    полос: принято, на проверку, судья отказал бы (`would_reject`), отсечено и «ещё не судили»
    (`pending`) — без последней плитки во время судьи не сходились."""
    lanes = view.lanes
    return {
        "hosts": sum(lanes.values()),
        "accepted": lanes.get(Lane.ACCEPT, 0),
        "review": lanes.get(Lane.REVIEW, 0),
        "would_reject": lanes.get(Lane.WOULD_REJECT, 0),
        "rejected": lanes.get(Lane.REJECT, 0),
        "pending": lanes.get(Lane.PENDING, 0),
        "no_address": sum(count for _, count in view.no_address),
        "leads": sum(view.leads.values()),
    }
