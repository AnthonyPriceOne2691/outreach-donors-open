"""Разбор первых писем перед возобновлением рассылки, только чтение.

Порядок проверок следует Sending.send. Голый шаблон определяется правилом
автоотправки. Готовность означает прохождение локальных проверок на момент
разбора. DNS и транспорт не вызываются, дневной остаток не резервируется.
В разбор входят и доноры из «кому не пишем», исключённые из queued_count.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.features.core import stages, window
from backend.features.core.domain import MessageStatus, Stage
from backend.features.core.models.domain import DomainModel
from backend.features.core.models.donor import ContactModel
from backend.features.core.models.outreach import CampaignModel, MessageModel
from backend.features.crawl.niche import NICHE
from backend.features.letters import compose, mailbox, unsubscribe
from backend.features.letters.chain import FIRST_STEP
from backend.features.letters.donor_standing import Refusal
from backend.features.letters.offer_standing import OfferRefused
from backend.features.letters.repository import left_as_template
from backend.features.letters.review_batch import PAGE, Batch, Target
from backend.features.outreach import limits


class Audience(StrEnum):
    DONORS = "доноры"
    LINKS = "рекламодатели по ссылке"
    NICHE = "бизнесы ниши"


class Reason(StrEnum):
    ADDRESS = "нет адреса получателя"
    STOPLIST = "стоп-лист"
    ROLE = "сайт в работе у другого направления"
    DECISION = "нет решения человека"
    REJECTED = "человек отклонил адресата"
    REMOVED = "рекламодатель снят"
    EXCLUDED = "кому не пишем"
    LINK = "ссылка снята"
    PRICE = "цена устарела или снята"
    TEMPLATE = "голый шаблон"
    INCOMPLETE = "письмо не заполнено"
    UNSUBSCRIBE = "нет ссылки отписки"
    WINDOW = "вне окна получателя"
    ZONE = "часовой пояс неизвестен"
    NO_BOX = "нет доступного ящика"
    LIMIT = "предел дня"
    CONFIG = "лимит не прочитан"
    READY = "готово"


_NEXT = {
    Reason.ADDRESS: "Проверить контакт и пересобрать письмо",
    Reason.STOPLIST: "Исключить письмо из очереди, сохранить запрет",
    Reason.ROLE: "Проверить переписку другого направления и убрать дубль",
    Reason.DECISION: "Передать адресата человеку на рассмотрение",
    Reason.REJECTED: "Убрать письмо отклонённому адресату",
    Reason.REMOVED: "Убрать письмо снятому рекламодателю",
    Reason.EXCLUDED: "Исключить письмо из рассылки",
    Reason.LINK: "Проверить действующую ссылку и пересобрать предложение",
    Reason.PRICE: "Проверить цену и при необходимости перезапросить её",
    Reason.TEMPLATE: "Переписать письмо и проверить текст",
    Reason.INCOMPLETE: "Заполнить пропуски в письме и проверить подпись",
    Reason.UNSUBSCRIBE: "Проверить ссылку отписки и пересобрать письмо",
    Reason.WINDOW: "Дождаться рабочего окна получателя",
    Reason.ZONE: "Уточнить часовой пояс получателя",
    Reason.NO_BOX: "Проверить ящики и паузы на экране доменов рассылки",
    Reason.LIMIT: "Повторно проверить остаток после смены суток UTC",
    Reason.CONFIG: "Проверить настройку дневного лимита направления",
    Reason.READY: "Учесть в прогнозе первого дня после разрешения рассылки",
}

_DONOR = {
    Refusal.REJECTED: Reason.REJECTED,
    Refusal.UNDECIDED: Reason.DECISION,
    Refusal.NOT_WRITING: Reason.EXCLUDED,
}
_OFFER = {
    OfferRefused.REMOVED: Reason.REMOVED,
    OfferRefused.DECLINED: Reason.REJECTED,
    OfferRefused.UNDECIDED: Reason.DECISION,
    OfferRefused.NOT_WRITING: Reason.EXCLUDED,
    OfferRefused.EXAMPLE: Reason.EXCLUDED,
    OfferRefused.WITHDRAWN: Reason.LINK,
    OfferRefused.SUPPLIER: Reason.LINK,
    OfferRefused.STALE_PRICE: Reason.PRICE,
}


@dataclass(frozen=True, slots=True)
class QueueRow:
    message_id: int
    stage: Stage
    audience: Audience
    reason: Reason
    next_step: str
    host: str
    waiting_days: int


@dataclass(frozen=True, slots=True)
class QueueReview:
    rows: tuple[QueueRow, ...]

    @property
    def total(self) -> int:
        return len(self.rows)

    @property
    def counts(self) -> dict[Audience, Counter[Reason]]:
        result: dict[Audience, Counter[Reason]] = {group: Counter() for group in Audience}
        for row in self.rows:
            result[row.audience][row.reason] += 1
        return result


def _audience(stage: Stage, audience: str) -> Audience:
    if stage is Stage.DONORS:
        return Audience.DONORS
    return Audience.NICHE if audience == NICHE else Audience.LINKS


def _box_reason(choice: mailbox.Choice) -> Reason:
    if choice.sender is not None:
        return Reason.READY
    words = choice.refusal
    if limits.DIRECTION_UNREAD in words:
        return Reason.CONFIG
    spent = (mailbox.TOMORROW, limits.DOMAIN_SPENT, limits.DIRECTION_SPENT, limits.BOX_CUT)
    if any(marker in words for marker in spent):
        return Reason.LIMIT
    return Reason.NO_BOX


def _content_reason(letter: MessageModel, stage: Stage, template: bool) -> Reason | None:
    if compose.unset_in(letter.body or ""):
        return Reason.INCOMPLETE
    if unsubscribe.refusal(letter, stage) is not None:
        return Reason.UNSUBSCRIBE
    return Reason.TEMPLATE if template else None


@dataclass(slots=True)
class _Review:
    session: AsyncSession
    now: datetime
    boxes: dict[Stage, Reason]

    async def reason(self, target: Target, batch: Batch, template: bool) -> Reason:
        letter, stage, email = target.letter, target.stage, target.email
        if not email:
            return Reason.ADDRESS
        if batch.held(target):
            return Reason.STOPLIST
        if (stage, letter.domain_id) in batch.elsewhere:
            return Reason.ROLE
        refused = batch.refusal(target, first=True)
        if refused is not None:
            return _DONOR[refused] if isinstance(refused, Refusal) else _OFFER[refused]
        content = _content_reason(letter, stage, template)
        if content is not None:
            return content
        return await self._availability(letter, stage, email)

    async def _availability(self, letter: MessageModel, stage: Stage, email: str) -> Reason:
        what = f"Письмо №{letter.id}"
        target = await stages.recipient(self.session, letter, stage, email, what)
        policy = await stages.mail_policy(self.session, stage, what)
        late = window.check(policy.window, target.zones, self.now)
        if late is not None:
            return Reason.ZONE if late.delay is None else Reason.WINDOW
        # У первых писем выбор зависит только от этапа и момента разбора.
        if stage not in self.boxes:
            choice = await mailbox.choose(
                self.session, letter, stage=stage, thread_sender_id=None, now=self.now
            )
            self.boxes[stage] = _box_reason(choice)
        return self.boxes[stage]


async def queue_review(
    session: AsyncSession, *, now: datetime | None = None, only: Stage | None = None
) -> QueueReview:
    """Все первые письма двух этапов в порядке очереди, без адресов и текстов в отчёте."""
    at = now or datetime.now(UTC)
    at = at.astimezone(UTC) if at.tzinfo is not None else at.replace(tzinfo=UTC)
    review = _Review(session, at, {})
    statement = (
        select(
            MessageModel,
            CampaignModel.stage,
            CampaignModel.audience,
            DomainModel.host,
            ContactModel.email,
            left_as_template().is_(True),
        )
        .join(CampaignModel, CampaignModel.id == MessageModel.campaign_id)
        .join(DomainModel, DomainModel.id == MessageModel.domain_id)
        .outerjoin(ContactModel, ContactModel.id == MessageModel.contact_id)
        .where(
            MessageModel.status == MessageStatus.QUEUED,
            MessageModel.step == FIRST_STEP,
            CampaignModel.stage.in_((Stage.DONORS, Stage.ADVERTISERS)),
        )
        .order_by(MessageModel.id)
        .execution_options(yield_per=PAGE)
    )
    if only is not None:
        statement = statement.where(CampaignModel.stage == only)
    rows: list[QueueRow] = []
    with session.no_autoflush:
        found = await session.stream(statement)
        try:
            async for records in found.partitions(PAGE):
                page = [record._tuple() for record in records]
                targets = [Target(m, s, a, h, e) for m, s, a, h, e, _ in page]
                batch = await Batch.load(session, targets, at)
                for target, item in zip(targets, page, strict=True):
                    reason = await review.reason(target, batch, item[5])
                    group = _audience(target.stage, target.audience)
                    created = target.letter.created_at.astimezone(UTC).date()
                    rows.append(
                        QueueRow(
                            target.letter.id,
                            target.stage,
                            group,
                            reason,
                            _NEXT[reason],
                            target.host,
                            max(0, (at.date() - created).days),
                        )
                    )
        finally:
            await found.close()
    return QueueReview(tuple(rows))
