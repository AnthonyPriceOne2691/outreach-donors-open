"""Проверка назначения главной цены перед записью в карточку донора.

Совпадение числа с письмом не гарантирует совпадения сайта, услуги,
срока и валюты. При противоречии оставляем выбор человеку.
"""

from __future__ import annotations

import logging
import re
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from backend.features.core.models.domain import DomainModel
from backend.features.core.models.outreach import ReplyModel
from backend.features.replies import money
from backend.features.replies.extract import MAX_ATTACHED_CHARS, Extracted
from backend.features.replies.inbound import Incoming
from backend.features.replies.quoting import written_by_hand
from backend.features.replies.repository import ReplyRepository

logger = logging.getLogger(__name__)

_HOST = re.compile(
    r"(?<![\w@.-])(?:[\w-]{1,63}\.)+(?:[^\W\d_]{2,63}|xn--[a-z0-9-]{2,59})(?![\w-])",
    re.I,
)
_ARTICLE = re.compile(r"\b(?:guest[ -]?post|article|post|стать\w*|пост\w*)\b", re.I)
_LINK = re.compile(r"\b(?:link|insertion|ссылк\w*|вставк\w*)\b", re.I)
_MONTH = re.compile(r"\b(?:monthly|month|месяц\w*|мес)\b", re.I)
_YEAR = re.compile(r"\b(?:yearly|year|annual(?:ly)?|год\w*)\b", re.I)


def _host_key(host: str) -> str:
    name = host.lower().rstrip(".").removeprefix("www.")
    try:
        return name.encode("idna").decode("ascii")
    except UnicodeError:
        logger.warning("Разбор цены: имя сайта не удалось привести к IDNA")
        return name


def _priced_hosts(text: str) -> dict[str, set[Decimal]]:
    """Связываем числа с сайтом в той же строке, до следующего сайта."""
    result: dict[str, set[Decimal]] = {}
    for line in text.splitlines():
        sites = list(_HOST.finditer(line))
        for index, site in enumerate(sites):
            end = sites[index + 1].start() if index + 1 < len(sites) else len(line)
            fragment = line[site.end() : end]
            values = money.numbers_in(fragment)
            if values:
                result.setdefault(_host_key(site.group()), set()).update(values)
    return result


async def _wrong_site(
    session: AsyncSession,
    reply: ReplyModel,
    text: str,
    price: Decimal,
) -> bool:
    sites = _priced_hosts(text)
    if not sites:
        return False
    domain_id = await ReplyRepository(session).domain_of(reply)
    if domain_id is None:
        return True
    domain = await session.get(DomainModel, domain_id)
    if domain is None:
        return True
    return price not in sites.get(_host_key(domain.host), set())


def _wrong_product(found: Extracted, price: Decimal) -> bool:
    articles = {o.price for o in found.offers if _ARTICLE.search(o.product)}
    if not articles or price in articles:
        return False
    return any(o.price == price and _LINK.search(o.product) for o in found.offers)


def _monthly(found: Extracted, text: str, price: Decimal) -> bool:
    periods = {o.period for o in found.offers if o.price == price}
    if "month" in periods and any(o.period == "year" for o in found.offers):
        return True
    if not (_MONTH.search(text) and _YEAR.search(text)):
        return False
    for number in money._NUMBER.finditer(text):
        if not money.appears_in(price, number.group()):
            continue
        tail = text[number.end() : number.end() + 32]
        following = re.split(r"[\d\n,;]", tail, maxsplit=1)[0]
        if _MONTH.search(following) and not _YEAR.search(following):
            return True
    return False


def _currency_at(text: str, start: int, end: int) -> set[str]:
    codes: set[str] = set()
    before = money._BEFORE.search(text, max(0, start - money._WINDOW), start)
    after = money._AFTER.match(text, end)
    for match, prefix in ((before, True), (after, False)):
        if match is None or not money._names_currency(match["token"], before=prefix):
            continue
        code = money.normalize_currency(match["token"].rstrip("."))
        if code is not None and code not in money.UNCODED.values():
            codes.add(code)
    return codes


def _wrong_currency(text: str, price: Decimal, currency: str | None) -> bool:
    if not currency:
        return False
    clean = money._without_links(text)
    codes: set[str] = set()
    for number in money._NUMBER.finditer(clean):
        if money.appears_in(price, number.group()):
            codes.update(_currency_at(clean, number.start(), number.end()))
    return bool(codes) and money.normalize_currency(currency) not in codes


def _evidence(incoming: Incoming) -> str:
    parts = [written_by_hand(incoming.for_model)]
    left = MAX_ATTACHED_CHARS
    for item in incoming.attached:
        if left <= 0:
            break
        part = item.text[:left]
        parts.append(part)
        left -= len(part)
    return "\n\n".join(parts)


async def check_purpose(
    session: AsyncSession,
    reply: ReplyModel,
    incoming: Incoming,
    found: Extracted,
) -> Extracted:
    """Только снизить уверенность. Цены и список предложений остаются при ответе."""
    price = found.price_white if found.price_white is not None else found.price_grey
    if price is None or found.confidence <= 0:
        return found
    text = _evidence(incoming)
    if await _wrong_site(session, reply, text, price):
        return found.lowered(0.0, "цена другого сайта или нашего сайта нет в прайсе")
    if _wrong_product(found, price):
        return found.lowered(0.0, "выбрана цена ссылки, хотя отдельно названа цена статьи")
    if _monthly(found, text, price):
        return found.lowered(0.0, "выбрана цена за месяц при наличии годовой цены")
    if _wrong_currency(text, price, found.currency):
        return found.lowered(0.0, "валюта рядом с ценой отличается от валюты разбора")
    return found
