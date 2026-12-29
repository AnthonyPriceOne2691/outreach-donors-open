"""Экран предупреждает о разных ценах, которые агент видит на одном языке письма."""

from __future__ import annotations

import pytest
from backend.features.sales import kb, kb_gaps
from backend.features.sales.agent import facts, moves
from backend.features.sales.agent.situation import Label, Situation
from backend.features.sales.models import KbKind


def _price(number: int, language: str, text: str, tag: str = "audit") -> kb.Fact:
    return kb.Fact(number, KbKind.PRICE_POLICY, language, tag.title(), text, (tag,))


def test_price_keeps_region_outside_letter_languages() -> None:
    entries = [
        _price(1, "pt-br", "$100"),
        _price(2, "pt-br", "$120"),
        _price(3, "pt", "$150"),
    ]
    conflicts = [gap for gap in kb_gaps.gaps(entries) if gap.price_conflict]
    expected = "Две цены у «audit»: $100 и $120, агент может назвать любую"
    assert [(gap.language, gap.words) for gap in conflicts] == [("pt-br", expected)]


def test_price_conflict_on_shared_second_tag() -> None:
    """№2835. Цены двух записей пересекаются только по второй метке."""
    entries = [
        kb.Fact(1, KbKind.PRICE_POLICY, "en-us", "Basic", "$100", ("basic", "review")),
        kb.Fact(2, KbKind.PRICE_POLICY, "en-gb", "Plus", "$120", ("plus", "review")),
    ]

    found = kb_gaps.gaps(entries)
    conflicts = [gap for gap in found if gap.price_conflict]
    expected = "Две цены у «review»: $100 и $120, агент может назвать любую"
    assert [(gap.language, gap.words) for gap in conflicts] == [("en", expected)]
    assert [line for line in kb_gaps.lines(found) if line.startswith("Две цены")] == [expected]


def test_price_en_region() -> None:
    entries = [_price(1, "en", "$100"), _price(2, "en-us", "$120")]
    situation = Situation(Label.ASKS_PRICE, tags=("audit",))
    move = moves.table().move(situation.label)
    selected = facts.chosen(entries, move=move, situation=situation, language="en")
    assert selected == entries

    found = kb_gaps.gaps(entries)
    conflicts = [gap for gap in found if gap.price_conflict]
    expected = "Две цены у «audit»: $100 и $120, агент может назвать любую"
    assert [(gap.language, gap.words) for gap in conflicts] == [("en", expected)]
    assert kb_gaps.lines(found).count(expected) == 1


@pytest.mark.parametrize(
    "entries",
    [
        [_price(1, "en-us", "Basic $100, extended $120")],
        [_price(1, "en", "$100"), _price(2, "ru", "$120")],
        [_price(1, "en", "$100"), _price(2, "en-us", "€120")],
        [_price(1, "en", "$100"), _price(2, "en-us", "$120", "design")],
        [_price(1, "en", "$100"), _price(2, "en-us", "$100")],
    ],
)
def test_price_region_without_conflict(entries: list[kb.Fact]) -> None:
    found = kb_gaps.gaps(entries)
    assert not any(gap.price_conflict for gap in found)
    assert not any(line.startswith("Две цены") for line in kb_gaps.lines(found))
