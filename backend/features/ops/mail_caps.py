"""Чтение суточного предела добивок и его источника для панели лимитов."""

from __future__ import annotations

import logging
from importlib import import_module
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from backend.features.core.domain import Stage

logger = logging.getLogger(__name__)

UNAVAILABLE = "политика этапа недоступна"


async def followup_daily(session: AsyncSession, stage: Stage) -> tuple[int | None, str]:
    """Вернуть действующий предел и источник. При отказе предел остаётся неизвестным."""
    limit_mail = import_module("backend.features.ops.limit_mail")
    try:
        policy = await limit_mail.stages.mail_policy(session, stage, "Лимит добивок с ящика")
    except limit_mail.stages.SalesNotConnectedError:
        logger.warning(
            "Суточный предел добивок для %s неизвестен, %s",
            stage.value,
            UNAVAILABLE,
            extra={"stage": stage.value},
        )
        return None, UNAVAILABLE

    cap = policy.followup_per_sender_per_day
    source = (
        "OUTREACH_FOLLOWUP_PER_SENDER_PER_DAY"
        if cap is None
        else "политика этапа MailPolicy.followup_per_sender_per_day"
    )
    daily: int = limit_mail.followup_caps.daily_cap(cap)
    return daily, source
