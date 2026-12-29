"""Готовность первых писем продаж для автосборки и объяснения состояния очереди.

Сверка цены использует правило отправки и набор переписки. Только подтверждённое
расхождение исключает письмо из готовых по этой причине. Неопределённая цена
обрабатывается так же, как при проверке перед отправкой.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from backend.features.core.models.outreach import MessageModel
from backend.features.sales import chain, letter, letter_price, sender
from backend.features.sales.models import SalesLeadModel, SalesThreadModel


@dataclass(frozen=True, slots=True)
class Queued:
    """Первые письма продаж в очереди глазами отправки и штатной пересборки."""

    #: Письма, которые уйдут как есть.
    ready: frozenset[int] = frozenset()
    #: Письма с прежней подписью, адресом, ценой или данными лида — к пересборке.
    redo: frozenset[int] = frozenset()
    #: Гипотезы этих писем.
    stale: frozenset[int] = frozenset()
    #: Адрес требует проверки или удержан правилом accept_all.first_letter.
    held: frozenset[int] = frozenset()
    #: Без пояса получателя письмо ждёт определения пояса, пересборка его не даст.
    zoneless: frozenset[int] = frozenset()
    #: Часть redo, которую отправка остановит из-за старой цены.
    stale_price: frozenset[int] = frozenset()

    @property
    def going(self) -> int:
        return len(self.ready)


async def old_price(
    session: AsyncSession,
    chains: dict[tuple[int | None, str], chain.Chain],
    message: MessageModel,
    lead: SalesLeadModel,
    host: str,
    link: SalesThreadModel,
    signer: sender.Sender,
) -> bool:
    """Правило отправки для первого письма. Цепочка читается один раз на набор и язык."""
    if message.answers_reply_id is not None:
        return False
    key = (link.chain_hypothesis_id, link.language)
    if key not in chains:
        chains[key] = await chain.of_set(session, *key)
    values = letter.values_of(lead, host)
    return letter_price.first_matches(message, signer, chains[key], values) is False
