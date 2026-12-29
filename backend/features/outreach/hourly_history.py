"""Часовой счёт добивок и перезапросов цены с включённой нижней границей."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timedelta
from importlib import import_module
from typing import cast

from sqlalchemy import ColumnElement, and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.features.core.models.outreach import MessageModel
from backend.features.letters.chain import FIRST_STEP, MAX_STEPS, RECHECK_STEP

HOUR = timedelta(hours=1)


def chain_followup() -> ColumnElement[bool]:
    """Шаг добивки цепочки в пределах её длины."""
    return and_(MessageModel.step > FIRST_STEP, MessageModel.step < MAX_STEPS)


def in_hourly_lane() -> ColumnElement[bool]:
    """Общее условие для прохода добивок и перезапроса цены."""
    followup_caps = import_module("backend.features.outreach.followup_caps")
    return or_(followup_caps.chain_followup(), MessageModel.step == RECHECK_STEP)


def _recent(now: datetime) -> ColumnElement[bool]:
    followup_caps = import_module("backend.features.outreach.followup_caps")
    return and_(followup_caps.in_hourly_lane(), MessageModel.sent_at >= now - followup_caps.HOUR)


async def this_hour_of(session: AsyncSession, sender_id: int, now: datetime) -> int:
    """Сколько писем ящика занимает часовой запас."""
    total = await session.scalar(
        select(func.count())
        .select_from(MessageModel)
        .where(MessageModel.sender_id == sender_id, _recent(now))
    )
    return int(total or 0)


def _by_box(rows: Iterable[tuple[int | None, datetime | None]]) -> dict[int, list[datetime]]:
    """Условия IN и сравнение времени исключают NULL в обоих столбцах."""
    history: dict[int, list[datetime]] = {}
    for box, sent_at in rows:
        history.setdefault(cast("int", box), []).append(cast("datetime", sent_at))
    return history


async def hourly_history(
    session: AsyncSession, now: datetime, boxes: set[int]
) -> dict[int, list[datetime]]:
    """Время отправок в порядке ухода для расчёта следующего свободного места."""
    if not boxes:
        return {}
    rows = await session.execute(
        select(MessageModel.sender_id, MessageModel.sent_at)
        .where(MessageModel.sender_id.in_(boxes), _recent(now))
        .order_by(MessageModel.sent_at)
    )
    return _by_box(rows.tuples())
