"""Добивки Аутрича с наступившим сроком. Только чтение.

Срок берём с предыдущего письма. Ответившие учитываются по перепискам
отдельно, даже если срок уже погашен. Цена первого предложения служит
предупреждением: отправка напоминания её повторно не проверяет.
Готовность локальная, без захвата, резервирования лимитов, DNS и почты.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import cast

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import outreach as cfg
from backend.features.core import stages, window
from backend.features.core.domain import ReplyKind, SenderStatus, Stage, ThreadStatus
from backend.features.core.models.advertisers import AdvertiserModel
from backend.features.core.models.domain import DomainModel
from backend.features.core.models.donor import ContactModel
from backend.features.core.models.outreach import (
    CampaignModel,
    MessageModel,
    ReplyModel,
    SenderModel,
    SendingDomainModel,
    ThreadModel,
)
from backend.features.crawl.niche import NICHE
from backend.features.letters import attempts, autosend_window, followup_claim, stoplist
from backend.features.letters.chain import FIRST_STEP
from backend.features.letters.donor_standing import Refusal, donor_refusal
from backend.features.letters.followup_rules import Rest
from backend.features.letters.offer_addresses import donor_geo_of
from backend.features.letters.offer_standing import OfferRefused, offer_refusal
from backend.features.outreach import followup_caps

_STAGES = (Stage.DONORS, Stage.ADVERTISERS)


class Reason(StrEnum):
    NO_BOX = "нет ящика переписки"
    DISABLED = "ящик выключен"
    PAUSED = "ящик на паузе"
    DOMAIN_PAUSED = "домен ящика на паузе"
    REST = "пауза между письмами"
    WINDOW = "вне окна получателя"
    DAY = "суточный предел добивок"
    HOUR = "часовой предел добивок"
    CLOSED = "адрес закрыт"
    ROLE = "сайт в работе у другого направления"
    REJECTED = "донора отклонили"
    DECISION = "нет решения человека"
    EXCLUDED = "кому не пишем"
    REMOVED = "рекламодатель снят"
    PRICE = "цена устарела или снята"
    READY = "готово"


_NEXT = {
    Reason.NO_BOX: "Проверить исходный ящик переписки",
    Reason.DISABLED: "Проверить причину выключения ящика",
    Reason.PAUSED: "Проверить причину паузы ящика",
    Reason.DOMAIN_PAUSED: "Проверить причину паузы домена",
    Reason.REST: "Дождаться окончания паузы между письмами",
    Reason.WINDOW: "Дождаться рабочего окна получателя",
    Reason.DAY: "Проверить доступный остаток после смены суток UTC",
    Reason.HOUR: "Дождаться освобождения часового лимита",
    Reason.CLOSED: "Исключить адрес из добивок",
    Reason.ROLE: "Проверить переписку другого направления",
    Reason.REJECTED: "Исключить отклонённого донора из добивок",
    Reason.DECISION: "Передать адресата человеку на рассмотрение",
    Reason.EXCLUDED: "Исключить адресата из рассылки",
    Reason.REMOVED: "Исключить снятого рекламодателя из добивок",
    Reason.PRICE: "Проверить актуальную цену предложения",
    Reason.READY: "Учесть добивку в прогнозе рассылки",
}
_DONOR = {
    Refusal.REJECTED: Reason.REJECTED,
    Refusal.UNDECIDED: Reason.DECISION,
    Refusal.NOT_WRITING: Reason.EXCLUDED,
}
_OFFER = {
    OfferRefused.REMOVED: Reason.REMOVED,
    OfferRefused.DECLINED: Reason.REMOVED,
    OfferRefused.NOT_WRITING: Reason.EXCLUDED,
    OfferRefused.UNDECIDED: Reason.DECISION,
    OfferRefused.EXAMPLE: Reason.EXCLUDED,
    OfferRefused.WITHDRAWN: Reason.REMOVED,
    OfferRefused.SUPPLIER: Reason.REMOVED,
    OfferRefused.STALE_PRICE: Reason.PRICE,
}


@dataclass(frozen=True, slots=True)
class DueRow:
    previous_id: int
    thread_id: int | None
    stage: Stage
    audience: str
    step: int
    sender_id: int | None
    due_at: datetime
    overdue_days: int
    reason: Reason
    next_step: str
    warning: Reason | None


@dataclass(frozen=True, slots=True)
class DueReview:
    rows: tuple[DueRow, ...]
    answered: tuple[int, ...]

    @property
    def total(self) -> int:
        return len(self.rows)


async def _answered(session: AsyncSession) -> tuple[int, ...]:
    """Одна строка на переписку с ответом человека, включая погашенные сроки."""
    found = await session.scalars(
        select(ThreadModel.id)
        .join(CampaignModel, CampaignModel.id == ThreadModel.campaign_id)
        .where(
            CampaignModel.stage.in_(_STAGES),
            select(ReplyModel.id)
            .where(ReplyModel.thread_id == ThreadModel.id, ReplyModel.kind == ReplyKind.HUMAN)
            .exists(),
        )
        .order_by(ThreadModel.id)
    )
    return tuple(found)


@dataclass(frozen=True, slots=True)
class _Boxes:
    rest: Rest
    busy: dict[int, datetime]
    today: dict[int, int]
    hour: dict[int, list[datetime]]

    @classmethod
    async def load(cls, session: AsyncSession, now: datetime) -> _Boxes:
        policies = {
            stage: await stages.mail_policy(session, stage, "Разбор добивок") for stage in _STAGES
        }
        rest = await Rest.load(session, now, policies=policies)
        today = await followup_caps.today_by_box(session, now)
        hour = await followup_caps.hourly_history(session, now, set(rest.by_box))
        return cls(rest, rest.busy(now), today, hour)

    def reason(self, sender: SenderModel | None, paused: datetime | None) -> Reason | None:
        if sender is None:
            return Reason.NO_BOX
        if not sender.enabled:
            return Reason.DISABLED
        if sender.status is SenderStatus.PAUSED:
            return Reason.PAUSED
        if paused is not None:
            return Reason.DOMAIN_PAUSED
        return self._limit(sender.id)

    def _limit(self, box: int) -> Reason | None:
        if box in self.busy:
            return Reason.REST
        if self.today.get(box, 0) >= self.rest.by_box[box].cap:
            return Reason.DAY
        if len(self.hour.get(box, ())) >= cfg.FOLLOWUP_PER_SENDER_PER_HOUR:
            return Reason.HOUR
        return None


async def _standing(
    session: AsyncSession, previous: MessageModel, stage: Stage, host: str, now: datetime
) -> tuple[Reason | None, Reason | None]:
    # Проверяем следующий шаг в памяти. Строка добивки в сессию не добавляется.
    reminder = MessageModel(
        domain_id=previous.domain_id,
        campaign_id=previous.campaign_id,
        thread_id=previous.thread_id,
        contact_id=previous.contact_id,
        step=previous.step + 1,
    )
    if stage is Stage.DONORS:
        donor = await donor_refusal(session, reminder, host=host)
        return (_DONOR[donor.reason] if donor is not None else None), None
    offer = await offer_refusal(session, reminder, host=host, now=now)
    if offer is not None:
        return _OFFER[offer.reason], None
    first = await session.scalar(
        select(MessageModel)
        .where(MessageModel.thread_id == previous.thread_id, MessageModel.step == FIRST_STEP)
        .order_by(MessageModel.id)
        .limit(1)
    )
    original = await offer_refusal(session, first, host=host, now=now) if first else None
    stale = original is not None and original.reason is OfferRefused.STALE_PRICE
    return None, Reason.PRICE if stale else None


async def _recipient(
    session: AsyncSession,
    previous: MessageModel,
    stage: Stage,
    host: str,
    email: str | None,
    closed: bool,
    now: datetime,
) -> tuple[Reason | None, Reason | None]:
    if closed or not email:
        return Reason.CLOSED, None
    if await stoplist.holding(
        session,
        stage=stage,
        domain_ids=[previous.domain_id],
        emails=[email],
    ):
        return Reason.CLOSED, None
    if await session.scalar(attempts.roles_elsewhere(previous.domain_id, stage)):
        return Reason.ROLE, None
    return await _standing(session, previous, stage, host, now)


async def _outside(
    session: AsyncSession, previous: MessageModel, stage: Stage, audience: str, now: datetime
) -> bool:
    geo = None
    if stage is Stage.ADVERTISERS and audience != NICHE:
        geo = await session.scalar(
            select(donor_geo_of(AdvertiserModel.best_donor_host)).where(
                AdvertiserModel.domain_id == previous.domain_id
            )
        )
    target = autosend_window.Addressee(
        previous.id, stage, audience, previous.domain_id, previous.campaign_id, geo
    )
    zones = await autosend_window.zones_of(session, [target])
    return not window.is_open(autosend_window.frame(), zones[previous.id], now)


async def due_review(session: AsyncSession, *, now: datetime | None = None) -> DueReview:
    """Сроки по возрастанию, затем по номеру предыдущего письма, как у прохода."""
    at = now or datetime.now(UTC)
    at = at.astimezone(UTC) if at.tzinfo is not None else at.replace(tzinfo=UTC)
    unsubscribed = (
        select(ReplyModel.id)
        .where(
            ReplyModel.thread_id == MessageModel.thread_id,
            ReplyModel.kind == ReplyKind.UNSUBSCRIBE,
        )
        .exists()
    )
    statement = (
        select(
            MessageModel,
            CampaignModel.stage,
            CampaignModel.audience,
            DomainModel.host,
            ContactModel.email,
            ThreadModel.status,
            unsubscribed,
            SenderModel,
            SendingDomainModel.paused_at,
        )
        .join(CampaignModel, CampaignModel.id == MessageModel.campaign_id)
        .join(DomainModel, DomainModel.id == MessageModel.domain_id)
        .outerjoin(ContactModel, ContactModel.id == MessageModel.contact_id)
        .outerjoin(ThreadModel, ThreadModel.id == MessageModel.thread_id)
        .outerjoin(
            SenderModel,
            (SenderModel.id == MessageModel.sender_id) & (SenderModel.stage == CampaignModel.stage),
        )
        .outerjoin(SendingDomainModel, SendingDomainModel.domain == SenderModel.domain)
        .where(*followup_claim.due(at), CampaignModel.stage.in_(_STAGES))
        .order_by(MessageModel.next_action_at, MessageModel.id)
        .execution_options(yield_per=200)
    )
    rows: list[DueRow] = []
    with session.no_autoflush:
        answered = await _answered(session)
        replied = set(answered)
        boxes = await _Boxes.load(session, at)
        found = await session.stream(statement)
        try:
            async for item in found.tuples():
                prev, stage, audience, host, email, status, off, sender, paused = item
                if prev.thread_id in replied:
                    continue
                closed = status is not ThreadStatus.OPEN or off
                reason, warning = await _recipient(session, prev, stage, host, email, closed, at)
                reason = reason or boxes.reason(sender, paused)
                if reason is None and await _outside(session, prev, stage, audience, at):
                    reason = Reason.WINDOW
                reason = reason or Reason.READY
                due = cast("datetime", prev.next_action_at).astimezone(UTC)
                rows.append(
                    DueRow(
                        previous_id=prev.id,
                        thread_id=prev.thread_id,
                        stage=stage,
                        audience=audience,
                        step=prev.step + 1,
                        sender_id=prev.sender_id,
                        due_at=due,
                        overdue_days=(at.date() - due.date()).days,
                        reason=reason,
                        next_step=_NEXT[reason],
                        warning=warning,
                    )
                )
        finally:
            await found.close()
    return DueReview(tuple(rows), answered)
