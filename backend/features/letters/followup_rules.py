"""Правила этапов и паузы ящиков на один проход добивок.

История загружается для всех участвующих ящиков по самой длинной возможной
паузе. Порядок по времени и номеру письма определяет последнее письмо ящика.
"""

from __future__ import annotations

import random
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import ColumnElement, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import outreach as cfg
from backend.features.core import stages
from backend.features.core.domain import Stage
from backend.features.core.models.outreach import MessageModel, SenderModel
from backend.features.core.window import Pace
from backend.features.outreach.followup_caps import chain_followup, daily_cap, sent_since
from backend.features.outreach.repository import DAILY_STEPS

PACED = frozenset({Stage.DONORS, Stage.ADVERTISERS, Stage.SALES})
SPREAD = 0.5
Draw = Callable[[int, int], float]


def seeded(box_id: int, letter_id: int) -> float:
    """Разброс одного письма одинаков во всех проходах."""
    return random.Random(f"followup:{box_id}:{letter_id}").uniform(-1.0, 1.0)  # noqa: S311 — не секрет


@dataclass(frozen=True, slots=True)
class Gaps:
    """Пауза с разбросом, зависящим от ящика и письма."""

    pace: Pace
    draw: Draw = seeded

    def after(self, box_id: int, letter_id: int) -> timedelta:
        return self.pace.gap * (1 + self.pace.spread * self.draw(box_id, letter_id))

    @property
    def longest(self) -> timedelta:
        return self.pace.gap * (1 + self.pace.spread)


def gaps(gap_min: int | None = None) -> Gaps:
    """Ноль отключает паузу, пустое значение наследует общую настройку."""
    minutes = cfg.FOLLOWUP_GAP_MIN if gap_min is None else gap_min
    return Gaps(Pace(timedelta(minutes=minutes), SPREAD))


@dataclass(frozen=True, slots=True)
class Rules:
    """Суточный предел и пауза этапа на один проход."""

    cap: int
    gaps: Gaps

    @classmethod
    def for_policy(cls, policy: stages.MailPolicy, override: Gaps | None = None) -> Rules:
        interval = gaps(policy.followup_gap_min) if override is None else override
        return cls(daily_cap(policy.followup_per_sender_per_day), interval)


def _counted() -> ColumnElement[bool]:
    """Ответ человеку в переписке паузу не задаёт."""
    return or_(MessageModel.step.in_(DAILY_STEPS), chain_followup())


async def _box_rules(
    session: AsyncSession, policies: Mapping[Stage, stages.MailPolicy], override: Gaps | None
) -> dict[int, Rules]:
    rules = {
        stage: Rules.for_policy(policy, override)
        for stage, policy in policies.items()
        if stage in PACED
    }
    boxes = await session.execute(
        select(SenderModel.id, SenderModel.stage).where(SenderModel.stage.in_(tuple(rules)))
    )
    return {box: rules[stage] for box, stage in boxes.tuples()}


@dataclass(slots=True)
class Rest:
    """Для каждого занятого ящика храним время окончания паузы."""

    gaps: Gaps
    paced: frozenset[int] = frozenset()
    until: dict[int, datetime] = field(default_factory=dict)
    by_box: dict[int, Rules] = field(default_factory=dict)

    @classmethod
    async def load(
        cls,
        session: AsyncSession,
        now: datetime,
        gaps: Gaps | None = None,
        *,
        policies: Mapping[Stage, stages.MailPolicy] | None = None,
    ) -> Rest:
        """Загрузить правила и учесть последние передачи писем почте."""
        if policies is None:
            policies = dict.fromkeys(PACED, stages.CURRENT)
        by_box = await _box_rules(session, policies, gaps)
        default = Rules.for_policy(stages.CURRENT, gaps)
        rest = cls(default.gaps, frozenset(by_box), by_box=by_box)
        await rest._load_history(session, now)
        return rest

    async def _load_history(self, session: AsyncSession, now: datetime) -> None:
        longest = max((rule.gaps.longest for rule in self.by_box.values()), default=timedelta(0))
        if longest <= timedelta(0):
            return
        handed = func.coalesce(MessageModel.sent_at, MessageModel.updated_at)
        rows = await session.execute(
            select(MessageModel.sender_id, MessageModel.id, handed)
            .where(MessageModel.sender_id.in_(self.paced), _counted())
            .where(sent_since(now - longest))
            .order_by(handed, MessageModel.id)
        )
        for box, letter, at in rows.tuples():
            self.took(box, letter, at)

    def _interval(self, box: int) -> Gaps:
        rule = self.by_box.get(box)
        return self.gaps if rule is None else rule.gaps

    def took(self, box: int | None, letter: int, at: datetime) -> None:
        """Начать паузу ящика с момента передачи письма почте."""
        if box is None or box not in self.paced:
            return
        interval = self._interval(box)
        if interval.pace.gap > timedelta(0):
            self.until[box] = at + interval.after(box, letter)

    def busy(self, now: datetime) -> dict[int, datetime]:
        return {box: until for box, until in self.until.items() if until > now}

    def free(self, now: datetime) -> tuple[ColumnElement[bool], ...]:
        """Удалённый ящик оставляем проходу, чтобы он объяснил задержку."""
        busy = self.busy(now)
        if not busy:
            return ()
        return (or_(MessageModel.sender_id.is_(None), MessageModel.sender_id.not_in(busy)),)
