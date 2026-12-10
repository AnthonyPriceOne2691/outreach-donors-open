"""Ответы рекламодателей, ждущие человека, — общее у разовых команд по хвосту.

`outreach lead-redirect` (переадресация) и `outreach lead-letters` (письма лиду без человека)
берут один и тот же хвост: ответ человека на этапе рекламодателей, который никто не разобрал.
Каждая команда добавляет к выборке своё условие, порядок — по переписке и времени прихода.
Аргументы у команд одни: предпросмотр по умолчанию, запись — `--write` с переписками или `--all`.
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import ColumnElement, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.features.core.domain import ReplyKind, Stage
from backend.features.core.models.domain import DomainModel
from backend.features.core.models.outreach import CampaignModel, ReplyModel, ThreadModel


def add_arguments(command: argparse.ArgumentParser, *, write: str, limit: int) -> None:
    """Переписки, все, запись (`write` — что делает она у команды), сколько ответов за раз."""
    command.add_argument("--threads", default="", help="номера переписок через запятую")
    command.add_argument("--all", action="store_true", help="все ждущие переписки (с --write)")
    command.add_argument("--write", action="store_true", help=write)
    command.add_argument("--limit", type=int, default=limit, help="сколько ответов взять за раз")


@dataclass(frozen=True, slots=True)
class Waiting:
    """Ответ человека рекламодателю, ждущий человека."""

    reply: ReplyModel
    thread_id: int
    host: str


async def waiting(
    session: AsyncSession,
    *conditions: ColumnElement[bool],
    thread_ids: Sequence[int] = (),
    limit: int,
) -> list[Waiting]:
    """Ждущие ответы с условиями команды — переписок `thread_ids` или все."""
    statement = (
        select(ReplyModel, ThreadModel.id, DomainModel.host)
        .join(ThreadModel, ThreadModel.id == ReplyModel.thread_id)
        .join(CampaignModel, CampaignModel.id == ThreadModel.campaign_id)
        .join(DomainModel, DomainModel.id == ThreadModel.domain_id)
        .where(
            CampaignModel.stage == Stage.ADVERTISERS,
            ReplyModel.kind == ReplyKind.HUMAN,
            ReplyModel.reviewed_at.is_(None),
            *conditions,
        )
        .order_by(ThreadModel.id, ReplyModel.created_at, ReplyModel.id)
        .limit(limit)
    )
    if thread_ids:
        statement = statement.where(ThreadModel.id.in_(list(thread_ids)))
    rows = (await session.execute(statement)).tuples().all()
    return [Waiting(reply=reply, thread_id=thread, host=host) for reply, thread, host in rows]
