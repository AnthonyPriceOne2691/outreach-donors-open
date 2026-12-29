"""Отказ с вопросом остаётся видимым человеку. Только выдуманные письма."""

from __future__ import annotations

import pytest
from backend.features.sales.reply_kind import KindFound, SalesKind
from backend.features.sales.reply_routes import Route, decide
from backend.features.sales.reply_second_look import needs_second_look

MANUAL = (
    "No thanks, but how much does the audit cost?",
    "Not now, but send details.",
    "We are not interested. Could you share your rates?",
    "No budget today. Please send a proposal.",
    "Not this quarter. Tell me more about the service.",
    "No thanks. What is included in the package?",
    "Not now. Can you provide pricing in euros?",
    "We will pass, but please quote the monthly price.",
    "Not interested in a call. Email me the details.",
    "No thanks. How long would it take?",
    "Not right now. Kindly forward the brochure.",
    "We are not ready. Show us a sample report.",
    "Not this month. Let me know the cost.",
    "No thanks, but I would like to know the price.",
    "Not now. Could you send a short overview",
    "No for now. Please explain the options.",
    "Not now. Do not send a brochure, but tell me the price.",
    "Not interested. Pricing?\n> Would you like a call?",
    "> Can we arrange a meeting?\nNot now, but please share details.",
    "Not now. See https://demo.example.test/info?item=2 and send a quote.",
    "Not now. Could you not send brochures? What is the price?",
    "No thanks. Can you not email me again? How much does it cost? ",
    "Not now. Please tell me the price and do not send brochures.",
    "No thanks. Don't send a brochure and please share your rates.",
    "Not now. Please name your price.",
    "We will pass for now, but name your monthly rate.",
    "Not interested today. Please email me the details in March.",
)

CLOSED = (
    "No thanks.",
    "Not now.",
    "We are not interested in this service.",
    "Please come back in March.",
    "Not this quarter. Try again next year.",
    "We have no budget at the moment.",
    "No thanks. Do not send details.",
    "Not now. Please don't send me a quote.",
    "No thanks. Don’t share our details.",
    "No need to send pricing.",
    "Please do not tell me more.",
    "Not interested. Could you not send any more brochures?",
    "We will pass. Never email us a proposal.",
    "Not now. https://demo.example.test/offer?send=details",
    "No thanks. www.demo.example.test/quote?price=1",
    "No thanks.\n> Can you tell me the price?",
    "Not now.\nOn Monday, Sales wrote:\n> Please send details.",
    "No thanks.\n-----Original Message-----\nWhat does it cost?",
    "> Please send a quote.\n> How much is it?",
    "Not interested.\n-- \nCan you send a proposal?",
    "Not now. Do not\nsend details.",
    "No thanks. Please don't\r\nshare your rates.",
    "Not now. Do not send brochures and do not email a quote.",
    "No thanks. Please do not send and share the proposal.",
    "Not now. Please email me in March.",
    "No thanks. Email us again next quarter.",
    "Not interested. Please do not name your price.",
)

EDGE_MANUAL = (
    "Hi, how are you? No thanks. How much does it cost?",
    "Hello! How are you doing? Not now. Please send details.",
    "No thanks. How are you calculating the price?",
    "Not now. Pricing?\n--\nCan we help you?",
    "No thanks. Please share rates.\n> What is included?",
    "Not now. Don't call me: what is the price?",
    "Don't send anything yet – how much is it?",
    "No calls (what are your rates?)",
    "Don't call me (what are your rates?)",
    "Do not send brochures – how much is it?",
    "Do not send brochures—pricing?",
    "Don't call me - pricing?",
    "Not now. Price\uff1f",
    "No thanks. Rates\u061f",
    "Don't call me: pricing\uff1f",
    "Do not send anything (rates\u061f)",
    "Could you not call me\u061f Pricing\uff1f",
)

EDGE_CLOSED = (
    "Hi, how are you? No thanks.",
    "Hello! How are you doing? Not now.",
    "How are you today? We are not interested.",
    "Not now.\n--\nCan we help you?",
    "No thanks.\r\n--\r\nPlease send a quote.",
    "Hi, how are you? No thanks.\n> Could you share your rates?",
    "Not now. https://demo.example.test/info?price=1&send=details",
    "do not send: not interested",
    "Don't call me – not now.",
    "Do not send brochures (not interested).",
    "Could you not send details\uff1f",
    "Could you not call me\u061f",
    "Not now.\n> Rates\uff1f",
    "No thanks.\n> Pricing\u061f",
    "Do not send: https://demo.example.test/offer?price=1",
)

REFUSALS = (SalesKind.NOT_INTERESTED, SalesKind.NOT_NOW)


def test_balanced_distinct_letters() -> None:
    assert len(MANUAL) == len(CLOSED) == 27
    assert len(set(MANUAL + CLOSED)) == 54


@pytest.mark.parametrize("kind", REFUSALS)
def test_can_i(kind: SalesKind) -> None:
    found = KindFound(kind, 0.95, quote="Not now")
    question = "Not now. Don't call me and can I get a quote?"
    assert needs_second_look(question)
    manual = decide(found, 0.8, text=question)
    assert manual.route is Route.MANUAL
    assert manual.waits is True
    assert "вопрос или просьба" in manual.reason

    refusal = "Not now. Don't call me."
    assert not needs_second_look(refusal)
    closed = decide(found, 0.8, text=refusal)
    assert closed.route is Route.CLOSED
    assert closed.waits is False
    assert closed == decide(found, 0.8)


@pytest.mark.parametrize("kind", REFUSALS)
@pytest.mark.parametrize("mark", ["?", "\uff1f", "\u061f"])
def test_negative_request_with_parenthetical_time(kind: SalesKind, mark: str) -> None:
    found = KindFound(kind, 0.95, quote="Not now")
    text = f"Not now. Could you not call me (after 6 pm){mark}"
    assert not needs_second_look(text)
    decision = decide(found, 0.8, text=text)
    assert decision.route is Route.CLOSED
    assert decision.waits is False
    assert decision == decide(found, 0.8)

    question = f"Not now. Don't call me (pricing{mark})"
    assert needs_second_look(question)
    manual = decide(found, 0.8, text=question)
    assert manual.route is Route.MANUAL
    assert manual.waits is True
    assert "вопрос или просьба" in manual.reason


@pytest.mark.parametrize("kind", REFUSALS)
@pytest.mark.parametrize("text", MANUAL + EDGE_MANUAL)
def test_refusal_with_request_waits(kind: SalesKind, text: str) -> None:
    found = KindFound(kind, 0.95, quote="Not now")
    assert needs_second_look(text)
    decision = decide(found, 0.8, text=text)
    assert decision.route is Route.MANUAL
    assert decision.waits is True
    assert "вопрос или просьба" in decision.reason
    assert "решает человек" in decision.reason


@pytest.mark.parametrize("kind", REFUSALS)
@pytest.mark.parametrize("text", CLOSED + EDGE_CLOSED)
def test_plain_refusal_stays_closed(kind: SalesKind, text: str) -> None:
    found = KindFound(kind, 0.95, quote="No thanks")
    assert not needs_second_look(text)
    decision = decide(found, 0.8, text=text)
    assert decision.route is Route.CLOSED
    assert decision.waits is False
    assert decision == decide(found, 0.8)


@pytest.mark.parametrize(
    ("kind", "route"),
    [
        (SalesKind.UNSUBSCRIBE, Route.UNSUBSCRIBE),
        (SalesKind.INTERESTED, Route.AGENT),
        (SalesKind.QUESTION, Route.AGENT),
        (SalesKind.WANTS_TO_TALK, Route.HANDOFF),
        (SalesKind.REFERRAL, Route.REFERRAL),
        (SalesKind.PARSE_FAILED, Route.MANUAL),
    ],
)
def test_other_routes_are_unchanged(kind: SalesKind, route: Route) -> None:
    found = KindFound(kind, 0.95, quote="Please unsubscribe me")
    decision = decide(found, 0.8, text="Please unsubscribe me. Can you confirm?")
    assert decision.route is route
    assert decision == decide(found, 0.8)


@pytest.mark.parametrize("kind", REFUSALS)
def test_confidence_and_optional_text(kind: SalesKind) -> None:
    found = KindFound(kind, 0.8, quote="Not now")
    assert decide(found, 0.8).route is Route.CLOSED
    assert decide(found, 0.8, text="Not now. Price?").route is Route.MANUAL
    uncertain = decide(found, 0.9)
    assert uncertain.route is Route.MANUAL
    assert uncertain.waits is True
    assert decide(found, 0.9, text="Not now. Price?") == uncertain
