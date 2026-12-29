"""Остаток UTC-дня возобновления продаж. Только чтение существующей очереди.

Окна считаются в местных датах каждого лида. Первые письма занимают общий
остаток направления и доменов один раз. Добивки остаются за ящиком переписки.
Уже начатая пауза добивок берётся из прохода, будущие паузы — по среднему
темпу прогноза. План предполагает снятие общей остановки рассылки.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from heapq import heapify, heappop, heappush
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import outreach as cfg
from backend.features.core import window
from backend.features.core.domain import SenderStatus, Stage
from backend.features.core.models.outreach import MessageModel, SenderModel
from backend.features.letters import followup_pace, forecast
from backend.features.letters.forecast_plan import Chains
from backend.features.outreach import capacity, followup_caps, limits, senders
from backend.features.outreach.repository import OutreachRepository
from backend.features.sales import resume_reasons
from backend.features.sales.policy import zones_of
from backend.features.sales.resume_rows import ResumeRow

AFTER_PAUSE_START = datetime(2026, 12, 17, tzinfo=UTC)


@dataclass(frozen=True, slots=True)
class Planned:
    row: ResumeRow
    sender_id: int
    at: datetime


@dataclass(frozen=True, slots=True)
class Day:
    now: datetime
    letters: tuple[Planned, ...]
    quiet_full: tuple[str, ...]
    blocked: str | None = None

    @property
    def first(self) -> int:
        return sum(item.row.first for item in self.letters)

    @property
    def followups(self) -> int:
        return len(self.letters) - self.first


@dataclass(frozen=True, slots=True)
class _Slot:
    row: ResumeRow
    box: int | None
    start: datetime
    end: datetime


def _intervals(
    frame: window.SendWindow, zone: ZoneInfo, start: datetime, end: datetime
) -> list[tuple[datetime, datetime]]:
    """В UTC-сутки могут попасть части двух местных рабочих дней."""
    day = start.astimezone(zone).date()
    last = (end - timedelta.resolution).astimezone(zone).date()
    result = []
    while day <= last:
        hours = window.hours_of(frame, zone, day)
        if hours is not None:
            left, right = max(start, hours[0]), min(end, hours[1])
            if left < right:
                result.append((left, right))
        day += followup_caps.DAY
    return result


async def _slots(
    session: AsyncSession,
    now: datetime,
    frame: window.SendWindow,
    decisions: Sequence[resume_reasons.Decision],
) -> list[_Slot]:
    end = followup_caps.day_start(now) + followup_caps.DAY
    ready = [
        item.row
        for item in decisions
        if item.reason is resume_reasons.Reason.READY and item.row.due_at < end
    ]
    facts = await resume_reasons._facts(session, [row.message_id for row in ready])
    result = []
    for row in ready:
        item = facts.get(row.message_id)
        if item is None or (zone := window.zone_of(zones_of(item.lead))) is None:
            continue
        start = max(now, row.due_at.astimezone(UTC))
        for left, right in _intervals(frame, zone, start, end):
            result.append(_Slot(row, item.message.sender_id, left, right))
    return sorted(result, key=_slot_order)


def _slot_order(slot: _Slot) -> tuple[datetime, datetime, int]:
    """При общем открытии первые идут по номеру, как в autosend_window.in_window.

    У добивок сохраняется приоритет назначенного срока.
    """
    priority = slot.start if slot.row.first else slot.row.due_at
    return slot.start, priority, slot.row.message_id


async def _today(session: AsyncSession, now: datetime) -> capacity.Today:
    every = await session.scalars(select(SenderModel).order_by(SenderModel.id))
    return capacity.today(
        every.all(),
        stage=Stage.SALES,
        sent=await OutreachRepository(session).sent_today(now=now, first_only=True),
        domains=await limits.sending_domains(session),
        cuts=await forecast._cuts(session, Stage.SALES, now),
        now=now,
    )


@dataclass(slots=True)
class _First:
    today: capacity.Today
    gap: timedelta
    sent: dict[int, int] = field(init=False)
    used: Counter[str] = field(default_factory=Counter)
    free: dict[int, datetime] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.sent = {box.sender.id: box.sent for box in self.today.boxes}

    def available(self, box: capacity.BoxToday) -> bool:
        sender = box.sender
        domain = self.today.left.domains.get(sender.domain, 0)
        return (
            sender.enabled
            and sender.status is not SenderStatus.PAUSED
            and not box.refused
            and self.sent[sender.id] < box.allowance
            and (domain is None or self.used[sender.domain] < domain)
        )

    def next_at(self, start: datetime) -> datetime | None:
        """Ближайшее освобождение ящика с остатком лимита."""
        return min(
            (
                max(start, self.free.get(box.sender.id, start))
                for box in self.today.boxes
                if self.available(box)
            ),
            default=None,
        )

    def take(self, slot: _Slot) -> Planned | None:
        boxes = [box.sender for box in self.today.boxes if self.available(box)]
        at = min((self.free.get(box.id, slot.start) for box in boxes), default=slot.end)
        at = max(at, slot.start)
        if at >= slot.end or at + self.gap > slot.end:
            return None
        ready = [box for box in boxes if self.free.get(box.id, at) <= at]
        choice = senders.pick(ready, sent_today=self.sent, stage=Stage.SALES, now=at)
        if choice is None:
            return None
        sender = choice.sender
        self.sent[sender.id] += 1
        self.used[sender.domain] += 1
        self.free[sender.id] = at + self.gap
        return Planned(slot.row, sender.id, at)


def _pop_first(
    pending: list[_Slot],
    opened: list[tuple[int, int, _Slot]],
    moment: datetime,
) -> _Slot:
    """Добавить открывшиеся окна и выбрать письмо с наименьшим номером."""
    while pending and pending[-1].start <= moment:
        slot = pending.pop()
        heappush(opened, (slot.row.message_id, len(pending), slot))
    return heappop(opened)[2]


def _first_order(slots: list[_Slot], plan: _First) -> Iterator[_Slot]:
    """На каждой свободной минуте выбираем старшее письмо открытых окон.

    Пока ящик отдыхает, может открыться окно письма с меньшим номером.
    Порядок открытия определяет только вход в очередь, как у прохода
    autosend_window.in_window порядок выбора определяет номер письма.
    """
    pending = [slot for slot in reversed(slots) if slot.row.first]
    opened: list[tuple[int, int, _Slot]] = []
    if not pending:
        return
    moment = pending[-1].start
    while pending or opened:
        if not opened:
            moment = max(moment, pending[-1].start)
        at = plan.next_at(moment)
        if at is None:
            return
        moment = at
        slot = _pop_first(pending, opened, moment)
        if moment < slot.end and moment + plan.gap <= slot.end:
            yield replace(slot, start=moment)


def _firsts(
    slots: list[_Slot],
    today: capacity.Today,
    pace: window.Pace | None,
) -> list[Planned]:
    plan = _First(today, pace.gap if pace else timedelta(0))
    remaining = today.left.total()
    result: dict[int, Planned] = {}
    for slot in _first_order(slots, plan):
        if len(result) >= remaining:
            break
        if slot.row.message_id in result:
            continue
        if (letter := plan.take(slot)) is not None:
            result[slot.row.message_id] = letter
    return list(result.values())


async def _recent(session: AsyncSession, now: datetime) -> dict[int, list[datetime]]:
    rows = await session.execute(
        select(MessageModel.sender_id, MessageModel.sent_at)
        .where(followup_caps.in_hourly_lane(), MessageModel.sent_at >= now - followup_caps.HOUR)
        .where(MessageModel.sent_at <= now, MessageModel.sender_id.is_not(None))
        .order_by(MessageModel.sent_at)
    )
    result: defaultdict[int, list[datetime]] = defaultdict(list)
    for box, sent in rows.tuples():
        if box is not None and sent is not None:
            result[box].append(sent)
    return result


@dataclass(slots=True)
class _Chain:
    free: datetime
    gap: timedelta
    room: int | None
    recent: list[datetime]
    firsts: list[datetime]

    def take(self, slot: _Slot, at: datetime) -> Planned | datetime | None:
        """Одна попытка. Время повтора не занимает место в суточном пределе."""
        cap = cfg.FOLLOWUP_PER_SENDER_PER_HOUR
        if not cap or self.room == 0 or slot.box is None:
            return None
        free = self._after_firsts(max(at, self.free))
        if free > at:
            return free
        if len(self.recent) >= cap and self.recent[-cap] >= at - followup_caps.HOUR:
            return at + followup_pace.POSTPONE
        self.recent.append(at)
        self.free = at + self.gap
        if self.room is not None:
            self.room -= 1
        return Planned(slot.row, slot.box, at)

    def _after_firsts(self, at: datetime) -> datetime:
        for first in self.firsts:
            if first > at:
                break
            at = max(at, first + self.gap)
        return at


async def _followups(
    session: AsyncSession,
    now: datetime,
    today: capacity.Today,
    slots: list[_Slot],
    firsts: list[Planned],
) -> list[Planned]:
    rest = await followup_pace.Rest.load(session, now, followup_pace.gaps())
    limits_for_day = Chains(
        cap=cfg.FOLLOWUP_PER_SENDER_PER_DAY,
        sent=await followup_caps.today_by_box(session, now),
    )
    recent = await _recent(session, now)
    times: defaultdict[int, list[datetime]] = defaultdict(list)
    for letter in firsts:
        times[letter.sender_id].append(letter.at)
    chains = {
        box.sender.id: _Chain(
            rest.until.get(box.sender.id, now),
            rest.gaps.pace.gap,
            limits_for_day.room(box.sender.id, today=True),
            recent.get(box.sender.id, []),
            sorted(times[box.sender.id]),
        )
        for box in today.boxes
        if box.sender.enabled and box.sender.status is not SenderStatus.PAUSED
    }
    return _schedule(slots, chains)


def _schedule(slots: list[_Slot], chains: dict[int, _Chain]) -> list[Planned]:
    """При равном времени сохраняем исходный порядок сроков и номеров писем."""
    waiting = [(slot.start, i) for i, slot in enumerate(slots) if not slot.row.first]
    heapify(waiting)
    result: dict[int, Planned] = {}
    while waiting:
        at, index = heappop(waiting)
        slot = slots[index]
        if slot.box is None or slot.box not in chains or slot.row.message_id in result:
            continue
        attempt = chains[slot.box].take(slot, at)
        if isinstance(attempt, datetime) and attempt < slot.end:
            heappush(waiting, (attempt, index))
        elif isinstance(attempt, Planned):
            result[slot.row.message_id] = attempt
    return list(result.values())


async def _quiet_full(
    session: AsyncSession, today: capacity.Today, firsts: list[Planned], now: datetime
) -> tuple[str, ...]:
    """Нужна история отправки до конца 16 декабря и полный кап в новом плане."""
    planned = Counter(letter.sender_id for letter in firsts)
    quiet = await session.scalars(
        select(MessageModel.sender_id)
        .where(MessageModel.sender_id.in_(list(planned)), MessageModel.sent_at <= now)
        .group_by(MessageModel.sender_id)
        .having(func.max(MessageModel.sent_at) < AFTER_PAUSE_START)
    )
    ids = set(quiet.all())
    return tuple(
        box.sender.email
        for box in today.boxes
        if now >= AFTER_PAUSE_START
        and box.sender.id in ids
        and planned[box.sender.id] == box.sender.daily_cap
    )


async def plan(
    session: AsyncSession,
    *,
    now: datetime,
    decisions: Sequence[resume_reasons.Decision] | None = None,
) -> Day:
    """Прогноз от момента включения. Можно передать классификацию на тот же момент."""
    if now.utcoffset() is None:
        raise ValueError("Укажите часовой пояс момента включения")
    moment = now.astimezone(UTC)
    with session.no_autoflush:
        blocked = await forecast._blocked(session, Stage.SALES)
        policy = await forecast._policy(session, Stage.SALES)
        if blocked or policy.window is None:
            return Day(moment, (), (), blocked or "Неизвестно окно продаж")
        if decisions is None:
            decisions = await resume_reasons.reasons(session, now=moment)
        slots = await _slots(session, moment, policy.window, decisions)
        today = await _today(session, moment)
        firsts = _firsts(slots, today, policy.pace)
        later = await _followups(session, moment, today, slots, firsts)
        quiet = await _quiet_full(session, today, firsts, moment)
        letters = sorted(firsts + later, key=lambda item: (item.at, item.row.message_id))
        return Day(moment, tuple(letters), quiet, capacity.unread(Stage.SALES))
