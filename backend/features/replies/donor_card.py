"""Ответ донора — в карточку донора: цена со всем, что донор сказал рядом, и сам ответ.

Запросы репозитория ответов, которые меняют чужие записи — `donors` и `domains` —
по правилам `donors/price.py`: `ReplyRepository` наследует их отсюда, и вызывающие
зовут их у него, как прежде. Отдельным модулем с 12.10.2026: цена донора стала
шире одного числа (серая, оплата, срок, тип ссылки, номер ответа), и репозиторий
упёрся в потолок длины файла; шов — по смыслу: здесь всё, что ответ кладёт донору.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import outreach as cfg
from backend.features.core.domain import PriceSource, ReplyKind, Stage
from backend.features.core.models.domain import DomainModel
from backend.features.core.models.donor import DonorModel
from backend.features.core.models.outreach import (
    CampaignModel,
    MessageModel,
    ReplyModel,
    ThreadModel,
)
from backend.features.donors.price import (
    NO_DETAILS,
    PriceDetails,
    put_answer,
    put_price,
    said_later,
)
from backend.features.replies.extract import WITHOUT_PRICE

LOCK_WAIT_MS = 2000


def reply_details(reply: ReplyModel) -> PriceDetails:
    """Что донор сказал рядом с ценой — как оно лежит у ответа: после разбора
    (`pipeline._write_back`) или после решения человека (`repository.confirm`)."""
    return PriceDetails(
        white=reply.price_white,
        grey=reply.price_grey,
        payment_methods=tuple(reply.payment_methods or ()),
        placement_days=reply.placement_days,
        link_type=reply.link_type,
        reply_id=reply.id,
    )


class DonorCardWrites:
    """Цена и ответ донора — в его карточку (часть `ReplyRepository`)."""

    _session: AsyncSession

    async def store_price(
        self,
        *,
        domain_id: int,
        price: Decimal,
        currency: str | None,
        offers: list[dict[str, Any]] | None,
        at: datetime | None = None,
        details: PriceDetails = NO_DETAILS,
    ) -> bool:
        """Перенести цену в карточку донора — вместе со всеми ценами того же
        ответа (`offers`, как они лежат у ответа) и тем, что донор сказал рядом
        (`details`, `reply_details`). `at` — когда ответ пришёл (пусто — сейчас);
        слово донора новее не перебивается (`price.said_later`) — `False`.

        Цена кладётся в той валюте, в которой её назвали: конвертации
        в сервисе нет, и подписать евро долларами значит записать
        неверное число. Список и подробности — всегда от того же ответа, что цена,
        и пустые затирают прежние: оплата чужого ответа рядом с новой ценой врала бы.
        Источник — «из ответа», и заметка с автором ручной цены уходят с ней.
        """
        at = at or datetime.now(UTC)
        domain, donor = await self._locked_card(domain_id)
        if donor is None or said_later(donor, domain, at):
            return False
        if domain is not None and await self._withdrawn_since(domain, at):
            return False
        put_price(
            donor,
            amount=price,
            currency=currency,
            at=at,
            source=PriceSource.REPLY,
            offers=offers,
            details=details,
        )
        return True

    async def record_seller_answer(
        self, *, domain_id: int, answer: str, reply_id: int | None, at: datetime
    ) -> bool:
        """Ответ самого донора — на домен, рядом с вердиктом судьи; `at` — когда ответ
        пришёл. Ответ старше лежащего на домене не ложится — `False`; «не продаём»
        и «бесплатно» снимают цену донора, названную не позже (`price.put_answer`).

        Вердикт судьи и решение человека не трогаются: по расхождению с ними
        считается, как часто отбор ошибается в главном для гест-постинга.
        """
        domain, donor = await self._locked_card(domain_id)
        if domain is None:
            return False
        return put_answer(domain, donor, answer=answer, reply_id=reply_id, at=at)

    async def _locked_card(self, domain_id: int) -> tuple[DomainModel | None, DonorModel | None]:
        """Оба пути захватывают сначала домен, затем донора до конца транзакции.

        У ожидавшего исполнителя обе записи могли остаться в кэше сессии.
        Перед перечитыванием сохраняем свои изменения от предыдущего шага разбора.
        При таймауте ошибку получает вызывающий для отката всей транзакции.
        """
        session = self._session
        setting = await session.execute(select(func.current_setting("lock_timeout")))
        previous: str = setting.scalar_one()
        limit = f"{LOCK_WAIT_MS}ms"
        if previous.endswith("ms") and 0 < int(previous[:-2]) < LOCK_WAIT_MS:
            limit = previous
        if previous == "1s":
            limit = previous
        await session.execute(select(func.set_config("lock_timeout", limit, True)))
        await session.flush()
        domain = await session.scalar(
            select(DomainModel)
            .where(DomainModel.id == domain_id)
            .with_for_update(key_share=True)
            .execution_options(populate_existing=True)
        )
        donor = await session.scalar(
            select(DonorModel)
            .where(DonorModel.domain_id == domain_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        await session.execute(select(func.set_config("lock_timeout", previous, True)))
        return domain, donor

    async def _withdrawn_since(self, domain: DomainModel, at: datetime) -> bool:
        """Позднее «продаём» без числа могло скрыть отказ на домене.

        Смотрим принятые ответы всех переписок донора по правилу `settled_answer`.
        Диалог определяет домен и этап, письмо используется только без диалога.
        """
        if domain.seller_answer_at is None or domain.seller_answer_at <= at:
            return False
        threads = (
            select(ThreadModel.id)
            .join(CampaignModel, CampaignModel.id == ThreadModel.campaign_id)
            .where(ThreadModel.domain_id == domain.id, CampaignModel.stage == Stage.DONORS)
        )
        messages = (
            select(MessageModel.id)
            .join(CampaignModel, CampaignModel.id == MessageModel.campaign_id)
            .where(MessageModel.domain_id == domain.id, CampaignModel.stage == Stage.DONORS)
        )
        belongs = ReplyModel.thread_id.in_(threads) | (
            ReplyModel.thread_id.is_(None) & ReplyModel.message_id.in_(messages)
        )
        accepted = ReplyModel.reviewed_at.is_not(None) | (
            ReplyModel.confidence >= cfg.PRICE_CONFIDENCE_THRESHOLD
        )
        withdrawn = select(ReplyModel.id).where(
            belongs,
            accepted,
            ReplyModel.kind == ReplyKind.HUMAN,
            ReplyModel.created_at > at,
            ReplyModel.placement.in_(WITHOUT_PRICE),
            ReplyModel.price_white.is_(None),
            ReplyModel.price_grey.is_(None),
        )
        return bool(await self._session.scalar(select(withdrawn.exists())))
