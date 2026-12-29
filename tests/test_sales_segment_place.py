"""Страна работы по тексту сайта и запасная подсказка по доменной зоне."""

from __future__ import annotations

import json
from dataclasses import replace

import pytest
from backend.config.judge import JudgeMode
from backend.features.sales import segment_judge as sj
from backend.features.sales.hypothesis_countries import CountryPolicy, OtherCountries
from backend.features.sales.segment_facts import Place, SiteFacts, read
from backend.features.sales.segment_models import Lane
from backend.features.sales.segment_scope import Scope
from backend.features.sales.zone_country import country_of_host

GERMANY = Scope(frozenset({"DE"}), frozenset({"own"}))
ONLY_AT = "Wir liefern ausschließlich nach Österreich"
AUSTRIA = SiteFacts(
    kind="own",
    core="yes",
    quote="Wir fertigen individuelle Möbel",
    served=(Place(("AT",), ONLY_AT),),
    only=ONLY_AT,
)


@pytest.mark.parametrize("host", ["atelier-sample.de", "atelier-sample.com"])
@pytest.mark.parametrize("other", [OtherCountries.REVIEW, OtherCountries.ACCEPT])
def test_only_austria_rejects_even_with_a_german_zone(host: str, other: OtherCountries) -> None:
    verdict = sj.settle(
        host=host, policy=CountryPolicy(other), scope=GERMANY, said=sj.Said(AUSTRIA)
    )

    reason = f"сайт работает только в другом месте: «{ONLY_AT}»"
    assert (verdict.lane, verdict.rule) == (Lane.REJECT, "only_elsewhere")
    assert verdict.reason == reason
    assert sj.effective(verdict, JudgeMode.ENFORCE) == (Lane.REJECT, reason)
    assert sj.effective(verdict, JudgeMode.SHADOW) == (Lane.WOULD_REJECT, reason)


def test_only_austria_matches_one_of_two_segment_countries() -> None:
    """№2835. Достаточно совпадения с одной страной сегмента."""
    scope = replace(GERMANY, countries=frozenset({"DE", "AT"}))
    verdict = sj.settle(
        host="atelier-sample.com", policy=CountryPolicy(), scope=scope, said=sj.Said(AUSTRIA)
    )

    assert (verdict.lane, verdict.rule) == (Lane.ACCEPT, "segment_market")


def test_german_zone_still_counts_without_a_restriction() -> None:
    facts = replace(AUSTRIA, served=(Place(("AT",), "Lieferung nach Österreich"),), only="")
    verdict = sj.settle(
        host="atelier-sample.de", policy=CountryPolicy(), scope=GERMANY, said=sj.Said(facts)
    )

    assert (verdict.lane, verdict.rule) == (Lane.ACCEPT, "segment_market")


@pytest.mark.parametrize(
    "facts",
    [
        replace(AUSTRIA, home="DE", home_quote="Unser Sitz ist in Deutschland"),
        replace(
            AUSTRIA,
            served=(Place(("DE", "AT"), "Nur in Deutschland und Österreich"),),
            only="Nur in Deutschland und Österreich",
        ),
    ],
    ids=["business-country", "served-country"],
)
def test_germany_named_in_the_text_still_counts(facts: SiteFacts) -> None:
    verdict = sj.settle(
        host="atelier-sample.com", policy=CountryPolicy(), scope=GERMANY, said=sj.Said(facts)
    )

    assert (verdict.lane, verdict.rule) == (Lane.ACCEPT, "segment_market")


@pytest.mark.parametrize(
    ("raw", "expected", "dropped"),
    [("\u0131L", "", 1), ("il", "IL", 0), (" IL ", "IL", 0)],
)
def test_model_home_country_letters(raw: str, expected: str, dropped: int) -> None:
    quote = "Our furniture workshop is in Israel"
    text = sj.SiteText(((sj.PAGE_TITLE, quote),))
    body = SiteFacts("own", "yes", quote, home=raw, home_quote=quote).as_json()

    result = read(json.dumps(body), text)

    assert result.facts is not None
    assert result.facts.home == expected
    assert result.facts.home_quote == (quote if expected else "")
    assert result.facts.dropped == dropped


def test_model_served_drops_only_the_invalid_country() -> None:
    quote = "We deliver to Germany and worldwide"
    text = sj.SiteText(((sj.PAGE_TITLE, quote),))
    served = (Place(("\u0131L", " de ", "*"), quote),)
    body = SiteFacts("own", "yes", quote, served=served).as_json()

    result = read(json.dumps(body), text)

    assert result.facts is not None
    assert result.facts.served == (Place(("DE", "*"), quote),)
    assert result.facts.places == frozenset({"DE"})
    assert result.facts.world
    assert result.facts.dropped == 1


def test_israeli_idn_zone_matches_the_ascii_zone() -> None:
    assert country_of_host("studio-sample.xn--4dbrk0ce") == country_of_host("studio-sample.il")
    assert country_of_host("studio-sample.XN--4DBRK0CE.") == "IL"


@pytest.mark.parametrize("host", ["studio-sample.il", "studio-sample.xn--4dbrk0ce"])
def test_excluded_israel_rejects_both_zones(host: str) -> None:
    policy = CountryPolicy(OtherCountries.ACCEPT, excluded=frozenset({"IL"}))
    facts = SiteFacts(kind="own", core="yes", quote="We design custom furniture")
    verdict = sj.settle(host=host, policy=policy, scope=GERMANY, said=sj.Said(facts))

    assert (verdict.lane, verdict.rule) == (Lane.REJECT, "excluded_country")
    assert verdict.reason == (
        "страна бизнеса — Израиль (по доменной зоне): гипотеза не пишет компаниям оттуда"
    )
