"""Судья продаж сверяет цену вместе с валютой по фактам базы знаний."""

from __future__ import annotations

from decimal import Decimal

import pytest
from backend.features.sales.agent import judge_rules, reading

USD_FORMS = ("500 USD", "$500", "US$ 500")


@pytest.mark.parametrize(
    ("draft", "fact"),
    [
        ("$500", "€500"),
        ("€500", "$500"),
        ("500 USD", "500 EUR"),
        ("US$ 500", "€500"),
        ("R$ 500", "$500"),
        ("£500", "500 EUR"),
        ("$500", "500 товаров"),
    ],
)
def test_price_requires_the_same_currency(draft: str, fact: str) -> None:
    reasons = judge_rules.foreign_numbers(draft, incoming="", known=[fact])
    assert len(reasons) == 1
    assert reasons[0].startswith("сумма 500")


@pytest.mark.parametrize("draft", USD_FORMS)
@pytest.mark.parametrize("fact", USD_FORMS)
def test_us_dollar_spellings_are_equivalent(draft: str, fact: str) -> None:
    assert judge_rules.foreign_numbers(draft, incoming="", known=[fact]) == []


@pytest.mark.parametrize("fact", ["€500", "$500", "500 USD"])
def test_number_without_currency_can_use_a_price(fact: str) -> None:
    assert judge_rules.foreign_numbers("500", incoming="", known=[fact]) == []


@pytest.mark.parametrize("facts", [(), ("€500",), ("500",)])
def test_incoming_price_does_not_authorize_a_draft_price(facts: tuple[str, ...]) -> None:
    reasons = judge_rules.foreign_numbers("$500", incoming="Would $500 cover it?", known=facts)
    assert len(reasons) == 1
    assert reasons[0].startswith("сумма 500")


def test_plain_number_from_incoming_is_allowed() -> None:
    assert judge_rules.foreign_numbers("3 stores", incoming="We have 3 stores.", known=[]) == []


def test_one_matching_price_does_not_hide_another_currency() -> None:
    reasons = judge_rules.foreign_numbers("$500 and €500", incoming="", known=["$500"])
    assert len(reasons) == 1
    assert reasons[0].startswith("сумма 500")


def test_currencies_cannot_be_swapped_between_prices() -> None:
    facts = ("Audit $500", "Support €700")
    reasons = judge_rules.foreign_numbers("€500 and $700", incoming="", known=iter(facts))
    assert len(reasons) == 2
    assert reasons[0].startswith("сумма 500")
    assert reasons[1].startswith("сумма 700")
    assert judge_rules.foreign_numbers("500 USD and €700", incoming="", known=facts) == []


@pytest.mark.parametrize("draft", ["$500 €700", "500 USD 700 EUR"])
def test_adjacent_prices_keep_their_own_currencies(draft: str) -> None:
    assert judge_rules.foreign_numbers(draft, incoming="", known=["$500", "€700"]) == []


def test_grouped_amounts_keep_the_common_number_format() -> None:
    assert judge_rules.foreign_numbers("$1,250", incoming="", known=["1 250 USD"]) == []
    reasons = judge_rules.foreign_numbers("$1,250", incoming="", known=["€1 250"])
    assert len(reasons) == 1
    assert reasons[0].startswith("сумма 1250")


def test_price_inside_link_is_ignored_in_draft_and_facts() -> None:
    link = "https://agency.example/offer/$500"
    assert judge_rules.foreign_numbers(link, incoming="", known=[]) == []
    reasons = judge_rules.foreign_numbers("$500", incoming="", known=[link, "€500"])
    assert len(reasons) == 1
    assert reasons[0].startswith("сумма 500")


def test_currency_and_number_from_separate_facts_do_not_make_a_price() -> None:
    reasons = judge_rules.foreign_numbers("$500", incoming="", known=["USD", "500"])
    assert len(reasons) == 1
    assert reasons[0].startswith("сумма 500")


def test_amounts_interface_still_returns_decimal_values() -> None:
    assert reading.amounts_in("$500 and €500") == {Decimal("500")}


def test_attached_prefix_does_not_authorize_the_previous_number() -> None:
    reasons = judge_rules.foreign_numbers("€500", incoming="", known=["500 €700"])
    assert len(reasons) == 1
    assert reasons[0].startswith("сумма 500")


def test_attached_prefix_authorizes_the_following_number() -> None:
    assert judge_rules.foreign_numbers("€700", incoming="", known=["500 €700"]) == []
    assert reading.prices_in("500 €700") == {(Decimal("700"), "EUR")}


def test_attached_suffix_stays_with_the_previous_number() -> None:
    assert reading.prices_in("500€ 700") == {(Decimal("500"), "EUR")}
    assert judge_rules.foreign_numbers("€500", incoming="", known=["500€ 700"]) == []
    reasons = judge_rules.foreign_numbers("€700", incoming="", known=["500€ 700"])
    assert len(reasons) == 1
    assert reasons[0].startswith("сумма 700")


def test_missing_currency_normalization_blocks_price(monkeypatch: pytest.MonkeyPatch) -> None:
    """Если нормализатор не вернул код, совпадение числа не подтверждает цену."""
    monkeypatch.setattr(reading.money, "normalize_currency", lambda marker: None)
    assert reading.amounts_in("€500") == {Decimal("500")}
    assert reading.prices_in("€500") == set()
    reasons = judge_rules.foreign_numbers("€500", incoming="€500", known=["€500"])
    assert len(reasons) == 1
    assert reasons[0].startswith("сумма 500")
