"""Проверка назначения обеих цен перед записью в карточку донора.

Совпадение числа с письмом не гарантирует совпадения сайта, услуги,
срока и валюты. При противоречии оставляем выбор человеку.
"""

from __future__ import annotations

import logging
import re
from decimal import Decimal
from itertools import pairwise

from sqlalchemy.ext.asyncio import AsyncSession

from backend.features.core.models.domain import DomainModel
from backend.features.core.models.outreach import ReplyModel
from backend.features.replies import money
from backend.features.replies.extract import MAX_ATTACHED_CHARS, Extracted
from backend.features.replies.inbound import Incoming
from backend.features.replies.quoting import written_by_hand
from backend.features.replies.repository import ReplyRepository

logger = logging.getLogger(__name__)

# Без схемы число после двоеточия считаем портом только при продолжении URL.
_HOST = re.compile(
    r"(?<![\w@.-])(?P<scheme>https?://)?"
    r"(?P<host>(?:[\w-]{1,63}\.)+(?:[^\W\d_]{2,63}|xn--[a-z0-9-]{2,59}))(?![\w-])"
    r"(?(scheme)(?::\d+)?|(?::\d+(?=[/?#]))?)"
    r"(?:[/?#][^\s<>\"'|]*)?",
    re.I,
)
_ARTICLE = re.compile(r"\b(?:guest[ -]?post|article|post|стать\w*|пост\w*)\b", re.I)
_LINK = re.compile(r"\b(?:link|insertion|ссылк\w*|вставк\w*)\b", re.I)
_MONTH = re.compile(r"\b(?:monthly|month|месяц\w*|мес)\b", re.I)
_YEAR = re.compile(r"\b(?:yearly|year|annual(?:ly)?|год\w*)\b", re.I)
_TEXT_SIZE = re.compile(
    r"\s*[-–—]?\s*(?:слов(?:о|а)?|знак(?:а|ов)?|символ(?:а|ов)?|"
    r"words?|characters?|chars?)\b(?![.-]\w)",
    re.I,
)
_DURATION = re.compile(
    r"\s*[-–—]?\s*(?:(?:рабочих|календарных|business|calendar)\s+)?"
    r"(?:день|дня|дней|дн|сутки|суток|недел\w*|месяц\w*|мес|год|года|лет|"
    r"days?|weeks?|months?|years?)\b",
    re.I,
)


def _host_key(host: str) -> str:
    name = host.lower().rstrip(".").removeprefix("www.")
    try:
        return name.encode("idna").decode("ascii")
    except UnicodeError:
        logger.warning("Разбор цены: имя сайта не удалось привести к IDNA")
        return name


def _without_measurements(line: str) -> str:
    """Скрываем срок и объём текста, сохраняя позиции доменов и настоящих цен."""

    def mask(number: re.Match[str]) -> str:
        if _DURATION.match(line, number.end()) or _TEXT_SIZE.match(line, number.end()):
            return " " * len(number.group())
        return number.group()

    return money._NUMBER.sub(mask, line)


def _price_first(line: str, sites: list[re.Match[str]]) -> bool:
    """Определяем порядок колонок по краям строки, не захватывая соседний сайт."""
    before = line[: sites[0].start()]
    after = line[sites[-1].end() :]
    if money.amounts_in(before) and not money.amounts_in(after):
        return True
    return bool(money.numbers_in(before)) and not money.numbers_in(after)


def _site_fragment(
    line: str,
    sites: list[re.Match[str]],
    index: int,
    price_first: bool,
) -> str:
    site = sites[index]
    if price_first:
        start = sites[index - 1].end() if index else 0
        return line[start : site.start()]
    end = sites[index + 1].start() if index + 1 < len(sites) else len(line)
    return line[site.end() : end]


def _offer_parts(line: str, sites: list[re.Match[str]]) -> list[str]:
    """Разделяем предложения между сайтами, сохраняя адреса и дробные цены."""
    parts: list[str] = []
    start = 0
    for left, right in pairwise(sites):
        gap = line[left.end() : right.start()]
        # Явная граница прайса важнее пунктуации внутри описания услуги.
        # Повтор одного знака с пробелами или без них образует одну границу.
        separators = list(re.finditer(r"\|(?:\s*\|)*", gap))
        if not separators:
            separators = list(re.finditer(r";(?:\s*;)*", gap))
        if not separators:
            separators = list(re.finditer(r"([,.])(?:\s*\1)*(?=\s)", gap))
        if len(separators) != 1:
            continue
        separator = separators[0]
        boundary = left.end() + separator.start()
        parts.append(line[start:boundary])
        start = left.end() + separator.end()
    parts.append(line[start:])
    return parts


def _site_prices(line: str, sites: list[re.Match[str]]) -> list[tuple[str, str]]:
    """Порядок цены и домена может меняться внутри одной строки."""
    prices: list[tuple[str, str]] = []
    for part in _offer_parts(line, sites):
        local_sites = list(_HOST.finditer(part))
        price_first = _price_first(part, local_sites)
        for index, site in enumerate(local_sites):
            fragment = _site_fragment(part, local_sites, index, price_first)
            prices.append((_host_key(site["host"]), fragment))
    return prices


def _continues_price(line: str, *, allow_bare: bool) -> bool:
    """Цена без валюты допустима сразу после сайта отдельно или с названием услуги."""
    if allow_bare and (
        money._NUMBER.fullmatch(line.strip()) or _ARTICLE.search(line) or _LINK.search(line)
    ):
        return bool(money.numbers_in(line))
    if money.amounts_in(line):
        return True
    label = re.search(
        r"\b(?:пометк\w*|маркировк\w*|labelled|unlabelled|sponsored)\b",
        line,
        re.I,
    )
    return label is not None and bool(money.numbers_in(line))


def _priced_hosts(text: str) -> dict[str, list[str]]:
    """Продолжение прайса допустимо только после строки с единственным сайтом."""
    result: dict[str, list[str]] = {}
    active: str | None = None
    allow_bare = False
    for raw_line in text.splitlines():
        sites = list(_HOST.finditer(raw_line))
        line = _without_measurements(raw_line)
        if not sites:
            if active is not None and _continues_price(line, allow_bare=allow_bare):
                result.setdefault(active, []).append(line)
            else:
                active = None
            allow_bare = False
            continue
        active = None
        allow_bare = False
        for host, fragment in _site_prices(line, sites):
            numbers = money.numbers_in(fragment)
            if len(sites) == 1:
                active = host
                allow_bare = not numbers
            if numbers:
                result.setdefault(host, []).append(fragment)
    return result


async def _donor_fragments(
    session: AsyncSession,
    reply: ReplyModel,
    text: str,
) -> list[str] | None:
    """None означает отсутствие прайса по сайтам, пустой список — отсутствие донора."""
    sites = _priced_hosts(text)
    if not sites:
        return None
    domain_id = await ReplyRepository(session).domain_of(reply)
    if domain_id is None:
        return []
    domain = await session.get(DomainModel, domain_id)
    if domain is None:
        return []
    return sites.get(_host_key(domain.host), [])


def _price_context(text: str, fragments: list[str] | None, price: Decimal) -> str | None:
    if fragments is None:
        clean = _HOST.sub(" ", text)
        if money.appears_in(price, text) and not money.appears_in(price, clean):
            return None
        return clean
    matching = [part for part in fragments if money.appears_in(price, part)]
    return "\n".join(matching) or None


def _link_price_in_text(text: str, price: Decimal) -> bool:
    """Ищем отдельную цену ссылки, если модель пропустила её в списке."""
    clean = money._without_links(text)
    for part in re.split(r"[\n;|]|[,.](?!\d)", clean):
        if not _LINK.search(part) or _ARTICLE.search(part):
            continue
        if money.numbers_in(part) == {price}:
            return True
    return False


def _wrong_product(found: Extracted, price: Decimal, context: str) -> bool:
    articles = {o.price for o in found.offers if _ARTICLE.search(o.product)}
    if not articles or price in articles:
        return False
    if any(o.price == price and _LINK.search(o.product) for o in found.offers):
        return True
    return _link_price_in_text(context, price)


def _monthly(found: Extracted, text: str, price: Decimal) -> bool:
    periods = {o.period for o in found.offers if o.price == price}
    if "month" in periods and any(o.period == "year" for o in found.offers):
        return True
    return _monthly_in_text(text, price)


def _monthly_in_text(text: str, price: Decimal) -> bool:
    """При наличии обоих периодов проверяем срок рядом с выбранной ценой."""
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
    if not found.has_price or found.confidence <= 0:
        return found
    text = _evidence(incoming)
    fragments = await _donor_fragments(session, reply, text)
    for price in (found.price_white, found.price_grey):
        if price is None:
            continue
        context = _price_context(text, fragments, price)
        if context is None:
            return found.lowered(0.0, "цена другого сайта или нашего сайта нет в прайсе")
        if _wrong_product(found, price, context):
            return found.lowered(0.0, "выбрана цена ссылки, хотя отдельно названа цена статьи")
        if _monthly(found, text, price):
            return found.lowered(0.0, "выбрана цена за месяц при наличии годовой цены")
        if _wrong_currency(context, price, found.currency):
            return found.lowered(0.0, "валюта рядом с ценой отличается от валюты разбора")
    return found
