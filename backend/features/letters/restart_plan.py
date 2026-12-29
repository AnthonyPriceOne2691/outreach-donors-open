"""Первый день после включения очереди Аутрича. Только чтение.

Сутки и расход считаются по UTC. Как в прогнозе рассылки, часы берём
в самом частом поясе очереди, последующие паузы — средние. Первую
паузу каждого ящика определяет история фактической отправки.

Первые письма распределяем по свободным ящикам. Добивки сохраняют
ящик переписки и учитывают паузу после запланированных первых писем.
Прогноз предполагает неизменность очереди и успешную передачу почте.
"""

from __future__ import annotations

from collections import Counter, defaultdict, deque
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import outreach as cfg
from backend.features.core import stages
from backend.features.core.domain import SenderStatus, Stage
from backend.features.core.models.outreach import MessageModel, SenderModel, SendingDomainModel
from backend.features.letters import (
    autosend,
    autosend_window,
    due_review,
    followup_rules,
    forecast,
    forecast_plan,
    forecast_schedule,
    queue_review,
)
from backend.features.outreach import capacity, followup_caps, limits, senders
from backend.features.outreach.repository import OutreachRepository

SILENT_SINCE = datetime(2026, 12, 16, tzinfo=UTC)
_WAITING = frozenset(
    {
        due_review.Reason.READY,
        due_review.Reason.WINDOW,
        due_review.Reason.REST,
        due_review.Reason.HOUR,
    }
)


@dataclass(frozen=True, slots=True)
class BoxPlan:
    sender_id: int
    email: str
    allowance: int
    sent: int
    first: int
    followups: int
    last_sent_at: datetime | None
    silent_full: bool


@dataclass(frozen=True, slots=True)
class RestartPlan:
    stage: Stage
    start: datetime
    boxes: tuple[BoxPlan, ...]
    closed: str | None

    @property
    def first(self) -> int:
        return sum(box.first for box in self.boxes)

    @property
    def followups(self) -> int:
        return sum(box.followups for box in self.boxes)

    @property
    def silent_full(self) -> tuple[str, ...]:
        return tuple(box.email for box in self.boxes if box.silent_full)


@dataclass(slots=True)
class _Day:
    stage: Stage
    now: datetime
    every: list[SenderModel]
    domains: dict[str, SendingDomainModel]
    sent: dict[int, int]
    cuts: dict[int, int]
    span: capacity.Span
    clock: forecast_plan.Clock

    def today(self) -> capacity.Today:
        return capacity.today(
            self.every,
            stage=self.stage,
            sent=self.sent,
            domains=self.domains,
            cuts=self.cuts,
            now=self.now,
        )

    def choose(self, at: datetime, free: set[int], used: Counter[int]) -> int | None:
        screened = limits.screen(
            self.every,
            stage=self.stage,
            sent_today=used,
            domains=self.domains,
            direction_limit=cfg.direction_limit(self.stage.value),
            direction_unread=cfg.direction_unread(self.stage.value),
            cuts=self.cuts,
            now=at,
        )
        spot = senders.pick(
            [box for box in screened.fit if box.id in free],
            sent_today=used,
            stage=self.stage,
            now=at,
        )
        return None if spot is None else spot.sender.id

    def _ready_at(self, box: SenderModel, start: datetime) -> datetime:
        """В момент окончания выдержки фильтр отправки заново проверит домен."""
        domain = self.domains.get(box.domain)
        if domain is None or domain.young_until is None:
            return start
        return max(start, domain.young_until)

    def first_times(self, supply: int, rests: dict[int, datetime]) -> dict[int, list[datetime]]:
        """По одной полной паузе на письмо, как у дневного плана."""
        start, end = self.span.start, self.span.end
        if start is None or end is None or not supply:
            return {}
        pace = autosend.pace()
        ready = {
            box.id: max(self._ready_at(box, start), rests.get(box.id, start))
            for box in self.every
            if box.stage is self.stage and box.enabled and box.status is not SenderStatus.PAUSED
        }
        used = Counter(self.sent)
        result: defaultdict[int, list[datetime]] = defaultdict(list)
        while ready and supply:
            at = min(ready.values())
            if forecast_plan._per_box(pace, capacity.Span(at, end)) == 0:
                break
            free = {box for box, when in ready.items() if when <= at}
            chosen = self.choose(at, free, used)
            if chosen is None:
                for box in free:
                    del ready[box]
                continue
            result[chosen].append(at)
            used[chosen] += 1
            ready[chosen] = at + pace.gap
            supply -= 1
        return dict(result)


async def _history(session: AsyncSession, stage: Stage) -> dict[int, datetime]:
    """Последняя отправка любого вида. Ящики без истории отдельно не помечаем."""
    rows = await session.execute(
        select(SenderModel.id, func.max(MessageModel.sent_at))
        .join(MessageModel, MessageModel.sender_id == SenderModel.id)
        .where(SenderModel.stage == stage, MessageModel.sent_at.is_not(None))
        .group_by(SenderModel.id)
    )
    return {box: at for box, at in rows.tuples() if at is not None}


def _arrivals(
    review: due_review.DueReview,
    stage: Stage,
) -> dict[int, list[tuple[datetime, int]]]:
    arrivals: defaultdict[int, list[tuple[datetime, int]]] = defaultdict(list)
    for row in review.rows:
        if row.stage is stage and row.sender_id is not None and row.reason in _WAITING:
            arrivals[row.sender_id].append((row.due_at, 1))
    return dict(arrivals)


def _take(
    lane: forecast_schedule._BoxPlan,
    span: capacity.Span,
    gap: timedelta,
    room: int | None,
    first: list[datetime],
) -> int:
    """После каждого первого письма начинается новая пауза добивок."""
    start, end = span.start, span.end
    if start is None or end is None:
        return 0
    taken = 0
    for at in first:
        left = None if room is None else room - taken
        taken += lane.take(start, at, gap, left)
        lane.ready = max(lane.ready, at + gap)
        start = at
    return taken + lane.take(start, end, gap, None if room is None else room - taken)


async def _followups(
    session: AsyncSession,
    day: _Day,
    review: due_review.DueReview,
    first: dict[int, list[datetime]],
) -> dict[int, int]:
    arrivals = _arrivals(review, day.stage)
    if not arrivals or cfg.FOLLOWUP_PER_SENDER_PER_HOUR <= 0:
        return {}
    policy = await stages.mail_policy(session, day.stage, "Прогноз возобновления")
    clock = forecast._chain_clock(day.stage, day.clock, policy.followup_gap_min)
    rest = await followup_rules.Rest.load(session, day.now, policies={day.stage: policy})
    busy = rest.busy(day.now)
    recent = await followup_caps.hourly_history(session, day.now, set(arrivals))
    chains = forecast_plan.Chains(
        cap=followup_caps.daily_cap(policy.followup_per_sender_per_day),
        sent=await followup_caps.today_by_box(session, day.now),
        clock=clock,
    )
    gap = timedelta(0) if clock.pace is None else clock.pace.gap
    result: dict[int, int] = {}
    for box, pending in arrivals.items():
        lane = forecast_schedule._BoxPlan(
            ready=busy.get(box, day.now), recent=deque(recent.get(box, ())), pending=pending
        )
        result[box] = _take(lane, day.span, gap, chains.room(box, today=True), first.get(box, []))
    return result


def _box(
    found: capacity.BoxToday,
    first: int,
    followups: int,
    last: datetime | None,
    now: datetime,
) -> BoxPlan:
    sender = found.sender
    silent = (
        last is not None
        and last < SILENT_SINCE <= now
        and senders.warmup_state(sender, now=now).finished
        and first == sender.daily_cap
        and first > 0
    )
    return BoxPlan(
        sender.id, sender.email, found.allowance, found.sent, first, followups, last, silent
    )


@dataclass(frozen=True, slots=True)
class RestartReview:
    plan: RestartPlan
    queue: queue_review.QueueReview
    due: due_review.DueReview


async def restart_review(session: AsyncSession, stage: Stage, *, start: date) -> RestartReview:
    """В выгрузке только наступившие сроки. Прогноз учитывает и остаток суток."""
    plan, queue = await _calculate(session, stage, start=start)
    due = await due_review.due_review(session, now=plan.start, only=stage)
    return RestartReview(plan, queue, due)


async def restart_plan(session: AsyncSession, stage: Stage, *, start: date) -> RestartPlan:
    plan, _ = await _calculate(session, stage, start=start)
    return plan


async def _calculate(
    session: AsyncSession, stage: Stage, *, start: date
) -> tuple[RestartPlan, queue_review.QueueReview]:
    """Дата означает полночь UTC. Для datetime сохраняется минута включения."""
    if stage not in autosend.STAGES:
        raise ValueError("Прогноз возобновления доступен для доноров и рекламодателей")
    now = forecast_schedule.midnight(start)
    if isinstance(start, datetime):
        now = start.astimezone(UTC) if start.tzinfo is not None else start.replace(tzinfo=UTC)
    tomorrow = followup_caps.day_start(now) + followup_caps.DAY
    with session.no_autoflush:
        zone = await autosend_window.queue_zone(session, stage)
        clock = forecast_plan.Clock(autosend_window.frame(), zone, autosend.pace())
        span = capacity.span_of(clock.window, zone, now.date(), now)
        if span.end is not None and span.end > tomorrow:
            span = capacity.Span(span.start, tomorrow)
        every = list(await session.scalars(select(SenderModel).order_by(SenderModel.id)))
        day = _Day(
            stage=stage,
            now=now,
            every=every,
            domains=await limits.sending_domains(session),
            sent=await OutreachRepository(session).sent_today(now=now, first_only=True),
            cuts=await forecast._cuts(session, stage, now),
            span=span,
            clock=clock,
        )
        today = day.today()
        queue = await queue_review.queue_review(session, now=now, only=stage)
        # Выбор ящика при разборе отражает только момент включения. Выдержка домена
        # может закончиться внутри окна. Остатки и запреты проверяем в минуту выбора.
        eligible = (
            queue_review.Reason.READY,
            queue_review.Reason.WINDOW,
            queue_review.Reason.NO_BOX,
            queue_review.Reason.LIMIT,
        )
        supply = sum(row.stage is stage and row.reason in eligible for row in queue.rows)
        first = day.first_times(supply, await autosend.rests(session, stage, now))
        # Включаем и те сроки, которые наступят позднее в пределах первых суток.
        due = await due_review.due_review(
            session, now=tomorrow - timedelta(microseconds=1), only=stage
        )
        followups = await _followups(session, day, due, first)
        history = await _history(session, stage)
        boxes = tuple(
            _box(
                box,
                len(first.get(box.sender.id, [])),
                followups.get(box.sender.id, 0),
                history.get(box.sender.id),
                now,
            )
            for box in today.boxes
        )
    return RestartPlan(stage, now, boxes, span.closed or capacity.unread(stage)), queue
