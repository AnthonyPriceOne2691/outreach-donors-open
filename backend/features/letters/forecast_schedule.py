"""Расписание добивок по дням и ящикам без обращения к базе.

Фактическая пауза определяет первую доступную минуту ящика. Для следующих
писем ещё нет номера, поэтому прогноз использует среднюю паузу этапа.
Очередь сроков и история часа сохраняются при переходе к следующему дню.
"""

from __future__ import annotations

from collections import Counter, deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from heapq import heapify, heappop, heappush

from backend.config import outreach as cfg
from backend.features.core.domain import Stage
from backend.features.core.mail_policy import MailPolicy
from backend.features.letters import followup_pace
from backend.features.letters.forecast_plan import Chains, Clock
from backend.features.outreach import capacity, followup_caps


def midnight(day: date) -> datetime:
    return datetime.combine(day, time.min, tzinfo=UTC)


@dataclass(frozen=True, slots=True, kw_only=True)
class _StageChains(Chains):
    """Сроки внутри дня, фактические паузы и история отправок по ящикам."""

    arrivals: Mapping[int, Sequence[tuple[datetime, int]]]
    busy: Mapping[int, datetime]
    recent: Mapping[int, Sequence[datetime]]


@dataclass(slots=True)
class _BoxPlan:
    """Очередь добивок и состояние одного ящика на всём горизонте прогноза."""

    ready: datetime
    recent: deque[datetime]
    pending: list[tuple[datetime, int]]
    first: datetime | None = None

    def __post_init__(self) -> None:
        heapify(self.pending)

    def _hour_full(self, at: datetime) -> bool:
        # Письмо ровно час назад ещё учитывается, как в this_hour_of.
        while self.recent and self.recent[0] < at - followup_caps.HOUR:
            self.recent.popleft()
        return len(self.recent) >= cfg.FOLLOWUP_PER_SENDER_PER_HOUR

    def _place(self, at: datetime, gap: timedelta) -> bool:
        """Отдать одно письмо или вернуть всю группу в очередь с новым сроком."""
        due, count = heappop(self.pending)
        if self._hour_full(at):
            # Другой срок может наступить раньше повторной попытки этой группы.
            heappush(self.pending, (at + followup_pace.POSTPONE, count))
            return False
        if self.first is None:
            self.first = at
        self.recent.append(at)
        self.ready = at + gap
        if count > 1:
            heappush(self.pending, (due, count - 1))
        return True

    def take(self, start: datetime, end: datetime, gap: timedelta, room: int | None) -> int:
        """Заполнить окно до закрытия или исчерпания суточного запаса ящика."""
        taken = 0
        while self.pending and (room is None or taken < room):
            at = max(start, self.pending[0][0], self.ready)
            if at >= end:
                break
            if self._place(at, gap):
                taken += 1
        return taken


def _boxes(chains: _StageChains, now: datetime) -> dict[int, _BoxPlan]:
    """Каждый прогноз получает собственные копии очередей и истории часа."""
    return {
        box: _BoxPlan(
            ready=chains.busy.get(box, now),
            recent=deque(chains.recent.get(box, ())),
            pending=list(batches),
        )
        for box, batches in chains.arrivals.items()
    }


def _day(
    chains: _StageChains,
    clock: Clock,
    boxes: Mapping[int, _BoxPlan],
    day: date,
    now: datetime,
) -> Counter[int | None]:
    """Сроки без ящика остаются в дневном счёте без точного времени."""
    going: Counter[int | None] = Counter()
    if missing := chains.due.get(day, {}).get(None, 0):
        going[None] = missing
    span = capacity.span_of(clock.window, clock.zone, day, now)
    if span.closed is not None:
        return going
    start = span.start or max(now, midnight(day))
    end = span.end or midnight(day + timedelta(days=1))
    gap = timedelta(0) if clock.pace is None else clock.pace.gap
    for box, lane in boxes.items():
        room = chains.room(box, today=day == now.date())
        if taken := lane.take(start, end, gap, room):
            going[box] = taken
    return going


def _days(
    chains: _StageChains, clock: Clock, now: datetime, days: int
) -> tuple[Chains, dict[int, datetime]]:
    boxes = _boxes(chains, now)
    scheduled: dict[date, Counter[int | None]] = {}
    for offset in range(days):
        day = now.date() + timedelta(days=offset)
        scheduled[day] = _day(chains, clock, boxes, day, now)
    first = {box: lane.first for box, lane in boxes.items() if lane.first is not None}
    # План по дням повторно применяет окно и суточный предел. Пауза уже учтена.
    return Chains(scheduled, chains.cap, chains.sent, replace(clock, pace=None)), first


def _schedule(chains: Chains, now: datetime, days: int) -> tuple[Chains, dict[int, datetime]]:
    """Рассчитать точные сроки, когда известны ящики и часы окна."""
    if not isinstance(chains, _StageChains):
        return chains, {}
    if cfg.FOLLOWUP_PER_SENDER_PER_HOUR <= 0:
        return Chains(cap=chains.cap, sent=chains.sent, clock=chains.clock), {}
    clock = chains.clock
    if clock is None or not chains.due or (clock.window is not None and clock.zone is None):
        return chains, {}
    return _days(chains, clock, now, days)


def for_stage(
    chains: Chains, now: datetime, days: int, stage: Stage, policy: MailPolicy
) -> tuple[Chains, dict[int, datetime]]:
    """При наследовании обоих правил Продаж сохраняем прежний дневной план.

    Ближайший срок ящика при этом всегда учитывает фактическую паузу.
    """
    scheduled, first = _schedule(chains, now, days)
    if (
        stage is Stage.SALES
        and policy.followup_per_sender_per_day is None
        and policy.followup_gap_min is None
    ):
        scheduled = Chains(chains.due, chains.cap, chains.sent)
    return scheduled, first
