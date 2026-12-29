"""Атомарный захват срока добивки и данные для следующего письма цепочки.

Один запрос гасит срок. Транзакцию фиксирует проход до отправки.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from importlib import import_module

from sqlalchemy import ColumnElement, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.features.core.domain import ReplyKind, Stage
from backend.features.core.models.domain import DomainModel
from backend.features.core.models.outreach import CampaignModel, MessageModel, ReplyModel
from backend.features.letters import followup_refusal, thread_first
from backend.features.letters.building import attempt_of
from backend.features.outreach.repository import followup_pending


class FollowupError(RuntimeError):
    """Добивку отправить нельзя, и причина названа."""


@dataclass(frozen=True, slots=True)
class Claimed:
    """Данные предыдущего письма и номер следующего шага цепочки."""

    previous_id: int
    thread_id: int | None
    campaign_id: int
    domain_id: int
    contact_id: int | None
    sender_id: int | None
    step: int
    host: str
    #: Message-ID первого письма, если он известен.
    anchor: str | None
    #: Номер попытки наследуется из ключа предыдущего письма.
    attempt: int = 1
    #: У продаж ключ предыдущего письма содержит также контакт.
    previous_key: str = ""
    #: Ответы человека, уже известные при захвате открытой цепочки продаж.
    prior_sales_answers: tuple[int, ...] = ()
    #: Время записи захвата из RETURNING отличает повторный захват той же строки.
    claimed_at: datetime | None = None


def due(moment: datetime) -> tuple[ColumnElement[bool], ...]:
    """Письмо ждёт добивки и её срок наступил."""
    return (*followup_pending(), MessageModel.next_action_at <= moment)


def chained(stages: tuple[Stage, ...]) -> ColumnElement[bool]:
    """Подзапрос по этапам позволяет блокировать только строку письма."""
    campaigns = select(CampaignModel.id).where(CampaignModel.stage.in_(stages))
    return MessageModel.campaign_id.in_(campaigns)


async def _host(session: AsyncSession, domain_id: int) -> str:
    host = await session.scalar(select(DomainModel.host).where(DomainModel.id == domain_id))
    if not host:
        raise FollowupError(f"У домена №{domain_id} нет имени — добивку некому адресовать")
    return str(host)


async def claim(
    session: AsyncSession,
    moment: datetime,
    take: ColumnElement[bool],
    awake: tuple[ColumnElement[bool], ...],
) -> Claimed | None:
    """Погасить ближайший доступный срок. При равенстве сроков первым идёт старшее письмо."""
    followups = import_module("backend.features.letters.followups")
    pick = (
        select(MessageModel.id)
        .where(*followups._due(moment), take, *awake)
        .order_by(MessageModel.next_action_at, MessageModel.id)
        .limit(1)
        .with_for_update(skip_locked=True)
        .scalar_subquery()
    )
    # Снимок в самом запросе захвата исключает гонку с последующим чтением ответов.
    prior = (
        select(func.array_agg(ReplyModel.id))
        .where(
            chained((Stage.SALES,)),
            ReplyModel.thread_id == MessageModel.thread_id,
            ReplyModel.kind == ReplyKind.HUMAN,
        )
        .correlate(MessageModel)
        .scalar_subquery()
    )
    row = (
        await session.execute(
            followups._claim_due(pick).returning(
                MessageModel.id,
                MessageModel.thread_id,
                MessageModel.campaign_id,
                MessageModel.domain_id,
                MessageModel.contact_id,
                MessageModel.sender_id,
                MessageModel.step,
                MessageModel.internet_message_id,
                MessageModel.idempotency_key,
                prior,
                MessageModel.updated_at,
            )
        )
    ).first()
    if row is None:
        return None

    host = await followups._host(session, row[3])
    await followup_refusal.clear(session, row[1], row[6] + 1)
    anchor = await thread_first.anchor(session, row[1]) or row[7]
    if anchor is None:
        followups.logger.warning(
            "добивки: %s — у первого письма нет своего Message-ID, "
            "добивка уйдёт без заголовков цепочки",
            host,
        )
    claimed: Claimed = followups.Claimed(
        previous_id=row[0],
        thread_id=row[1],
        campaign_id=row[2],
        domain_id=row[3],
        contact_id=row[4],
        sender_id=row[5],
        step=row[6] + 1,
        host=host,
        anchor=anchor,
        attempt=attempt_of(row[8]),
        previous_key=row[8],
        prior_sales_answers=tuple(row[9] or ()),
        claimed_at=row[10],
    )
    return claimed


async def can_retry(session: AsyncSession, prepared: MessageModel | None) -> bool:
    """До сборки письма можно отложить саму цепочку. После сборки блокируем
    ждущий шаг до фиксации срока, чтобы отказ не затронул уже ушедшую добивку."""
    if prepared is None:
        return True
    from backend.features.core.domain import MessageStatus

    waiting = await session.scalar(
        select(MessageModel.id)
        .where(MessageModel.id == prepared.id, MessageModel.status == MessageStatus.QUEUED)
        .with_for_update()
    )
    return waiting is not None
