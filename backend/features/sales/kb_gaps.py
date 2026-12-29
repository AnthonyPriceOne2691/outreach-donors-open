"""Пустые разделы базы знаний — словами, на каждом языке писем: чего агент не скажет.

Агент работает и при пустых кейсах или ценах: промпт велит не называть цен, судья ловит
выдуманное. Но экран об этом молчал — и человек не знал, что агент на английском не приведёт
ни одного примера. Здесь — строка у каждого пустого раздела нужного языка (языки цепочек писем,
`chain_text.LANGUAGES`): что агент сделает без него.

**Правило — агента, не своё** (`agent/facts.py`): запись берётся на языке письма (`kb.speaks`),
а нет записей вида на нём — на любом, и писатель переведёт. Поэтому пустой раздел называется
по-разному: «на английском нет — агент возьмёт записи на русском и переведёт» и «на английском
нет — агент не приведёт ни одного примера», когда их нет ни на одном языке. Считаются только
включённые записи: выключенную агент не видит.

**Плашка экрана — строками с одним исходом** (`lines`, замечание владельца 10.11.2026 об экранах
продаж): иначе строки плашки одна за другой кончаются одними и теми же
словами «агент возьмёт записи на русском и переведёт». Разделы одного языка, которые агент
переведёт с одних и тех же языков, — одной строкой: «Пусто на английском: «о компании», услуги,
кейсы — агент возьмёт записи на русском и переведёт»; раздел, которого нет ни на одном языке, —
строкой на все языки сразу: его исход один, на каком языке ни пиши. Строка у каждого раздела
(`Gap.words`) остаётся как была: её читают и другие клиенты.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal

from backend.features.sales.agent.reading import prices_in
from backend.features.sales.chain_text import LANGUAGES, in_language
from backend.features.sales.kb import Fact, speaks
from backend.features.sales.models import KbKind

#: Вид записи — словами «чего нет» и что агент сделает без неё.
WITHOUT: dict[KbKind, tuple[str, str]] = {
    KbKind.BRIEF: ("Записей «о компании»", "агент пишет без фона: кто мы и что делаем"),
    KbKind.SERVICE: ("Услуг", "на вопрос об услугах агенту нечего ответить фактами"),
    KbKind.CASE: ("Кейсов", "агент не приведёт ни одного примера"),
    KbKind.OBJECTION: ("Возражений", "на возражение агент ответит без заготовленного ответа"),
    KbKind.PRICE_POLICY: ("Записей о ценах", "агент цен не назовёт и позовёт на созвон"),
    KbKind.FORBIDDEN: ("Записей «нельзя»", "агент не знает, чего не обещать, сверх правил судьи"),
    KbKind.CTA: ("Призыва", "агент позовёт по ссылке из «Отправителя» своими словами"),
}
#: Раздел словами в строке плашки — вид записи, как его зовёт колонка «Вид» экрана базы, но во
#: множественном: строка перечисляет разделы, а не записи.
SECTION: dict[KbKind, str] = {
    KbKind.BRIEF: "«о компании»",
    KbKind.SERVICE: "услуги",
    KbKind.CASE: "кейсы",
    KbKind.OBJECTION: "возражения",
    KbKind.PRICE_POLICY: "цены",
    KbKind.FORBIDDEN: "«нельзя»",
    KbKind.CTA: "призыв",
}


@dataclass(frozen=True, slots=True)
class Gap:
    """Пустой раздел на языке: вид, язык, на каких языках записи вида есть, и слова."""

    kind: KbKind
    language: str
    #: Языки, на которых записи этого вида есть: их агент переведёт. Пусто — нет ни на одном.
    elsewhere: tuple[str, ...]
    words: str
    price_conflict: bool = False


def _translates(elsewhere: Sequence[str]) -> str:
    """Исход раздела, записи которого есть на других языках: «агент возьмёт записи на русском и
    переведёт»; языки — словами, без повторов (`en` и `en-us` — один «английский»)."""
    others = dict.fromkeys(in_language(code).removeprefix("на ") for code in elsewhere)
    return f"агент возьмёт записи на {', '.join(others)} и переведёт"


def _gap(kind: KbKind, language: str, of_kind: Sequence[Fact]) -> Gap:
    what, without = WITHOUT[kind]
    elsewhere = tuple(sorted({fact.language for fact in of_kind}))
    if elsewhere:
        without = _translates(elsewhere)
    return Gap(kind, language, elsewhere, f"{what} {in_language(language)} нет — {without}")


def _price_language(fact: Fact) -> str:
    """Язык письма для сравнения цен. Если он не найден, сохраняем исходный код записи."""
    return next((code for code in LANGUAGES if speaks(fact, code)), fact.language)


def _price_groups(
    found: Sequence[Fact],
) -> dict[tuple[str, str, str], dict[int, set[Decimal]]]:
    """Цены включённых записей по языку, метке и валюте с сохранением номера записи."""
    groups: dict[tuple[str, str, str], dict[int, set[Decimal]]] = {}
    for fact in found:
        if fact.kind is not KbKind.PRICE_POLICY or not fact.tags:
            continue
        language = _price_language(fact)
        for amount, currency in prices_in(f"{fact.title}: {fact.text}"):
            for tag in fact.tags:
                group = groups.setdefault((language, tag, currency), {})
                group.setdefault(fact.id, set()).add(amount)
    return groups


def _price_words(amount: Decimal, currency: str) -> str:
    """Сумма без округления и лишних нулей после десятичной точки."""
    value = format(amount, "f")
    if "." in value:
        value = value.rstrip("0").rstrip(".")
    symbol = {"USD": "$", "EUR": "€", "GBP": "£", "RUB": "₽"}.get(currency)
    return f"{symbol}{value}" if symbol else f"{value} {currency}"


def _price_pair(entries: dict[int, set[Decimal]]) -> tuple[Decimal, Decimal] | None:
    """Выбираем две разные суммы, которые встречаются в разных записях."""
    if len(entries) < 2:
        return None
    low = min(min(amounts) for amounts in entries.values())
    owners = {number for number, amounts in entries.items() if low in amounts}
    # Если минимум есть в нескольких записях, любую из них можно взять второй.
    high = max(max(amounts) for number, amounts in entries.items() if owners != {number})
    return (low, high) if low != high else None


def _price_conflicts(found: Sequence[Fact]) -> list[Gap]:
    """Одна строка на сочетание языка, метки и валюты. Тарифы одной записи допустимы."""
    warnings: list[Gap] = []
    for (language, tag, currency), entries in sorted(_price_groups(found).items()):
        pair = _price_pair(entries)
        if pair is None:
            continue
        low = _price_words(pair[0], currency)
        high = _price_words(pair[1], currency)
        words = f"Две цены у «{tag}»: {low} и {high}, агент может назвать любую"
        warnings.append(Gap(KbKind.PRICE_POLICY, language, (), words, price_conflict=True))
    return warnings


def gaps(found: Sequence[Fact]) -> list[Gap]:
    """Пустые разделы по языкам писем, затем расхождения цен в разных записях."""
    empty: list[Gap] = []
    for language in LANGUAGES:
        for kind in KbKind:
            of_kind = [fact for fact in found if fact.kind is kind]
            if not any(speaks(fact, language) for fact in of_kind):
                empty.append(_gap(kind, language, of_kind))
    return empty + _price_conflicts(found)


def lines(found: Sequence[Gap]) -> list[str]:
    """Сохраняем группировку пустых разделов, расхождения цен показываем отдельно."""
    empty = [gap for gap in found if not gap.price_conflict]
    warnings = dict.fromkeys(gap.words for gap in found if gap.price_conflict)
    return _empty_lines(empty) + list(warnings)


def _empty_lines(found: Sequence[Gap]) -> list[str]:
    """Пустые разделы строками плашки: сначала разделы, которых нет ни на одном языке, — у каждого
    свой исход; затем по языку писем — разделы, которые агент переведёт с одних и тех же языков,
    одной строкой. Порядок — языков и видов набора, как у `gaps`."""
    nowhere = dict.fromkeys(gap.kind for gap in found if not gap.elsewhere)
    translated: dict[tuple[str, tuple[str, ...]], list[str]] = {}
    for gap in found:
        if gap.elsewhere:
            translated.setdefault((gap.language, gap.elsewhere), []).append(SECTION[gap.kind])
    said = [f"Пусто на всех языках: {SECTION[kind]} — {WITHOUT[kind][1]}" for kind in nowhere]
    return said + [
        f"Пусто {in_language(language)}: {', '.join(sections)} — {_translates(elsewhere)}"
        for (language, elsewhere), sections in translated.items()
    ]
