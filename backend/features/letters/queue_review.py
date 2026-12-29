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
from backend.features.letters import attempts, compose, mailbox, stoplist, unsubscribe
from backend.features.letters.chain import FIRST_STEP
from backend.features.letters.donor_standing import Refusal, donor_refusal
from backend.features.letters.offer_standing import OfferRefused, offer_refusal
from backend.features.letters.repository import left_as_template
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


async def _standing(
    session: AsyncSession, letter: MessageModel, stage: Stage, host: str, now: datetime
) -> Reason | None:
    if stage is Stage.DONORS:
        donor = await donor_refusal(session, letter, host=host)
        return _DONOR[donor.reason] if donor is not None else None
    offer = await offer_refusal(session, letter, host=host, now=now)
    return _OFFER[offer.reason] if offer is not None else None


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

    async def reason(
        self,
        letter: MessageModel,
        stage: Stage,
        host: str,
        email: str | None,
        template: bool,
    ) -> Reason:
        if not email:
            return Reason.ADDRESS
        held = await stoplist.holding(
            self.session, stage=stage, domain_ids=[letter.domain_id], emails=[email]
        )
        if held:
            return Reason.STOPLIST
        if await self.session.scalar(attempts.roles_elsewhere(letter.domain_id, stage)):
            return Reason.ROLE
        refused = await _standing(self.session, letter, stage, host, self.now)
        if refused is not None:
            return refused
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


async def queue_review(session: AsyncSession, *, now: datetime | None = None) -> QueueReview:
    """Все первые письма двух этапов в порядке очереди, без адресов и текстов в отчёте."""
    review = _Review(session, now or datetime.now(UTC), {})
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
        .execution_options(yield_per=200)
    )
    rows: list[QueueRow] = []
    with session.no_autoflush:
        found = await session.stream(statement)
        try:
            async for letter, stage, audience, host, email, template in found.tuples():
                reason = await review.reason(letter, stage, host, email, template)
                group = _audience(stage, audience)
                rows.append(QueueRow(letter.id, stage, group, reason, _NEXT[reason]))
        finally:
            await found.close()
    return QueueReview(tuple(rows))
