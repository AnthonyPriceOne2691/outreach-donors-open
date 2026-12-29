"""Короткие просьбы об отписке и служебное продолжение подтверждения заявки."""

from __future__ import annotations

import pytest
from backend.features.core.domain import ReplyKind
from backend.features.replies import classify, outcome
from tests.test_reply_kinds import verdict


@pytest.mark.parametrize(
    "text",
    ["Désinscription, SVP!", "Quero\nme descadastrar.", "Graag uitschrijven."],
)
def test_short_request_requires_author_text(text: str) -> None:
    got = verdict(f"{text}\n\n> Original offer")
    assert got.kind is ReplyKind.UNSUBSCRIBE
    assert got.rule == "отписка в тексте"
    assert got.reason is None
    assert outcome.decide(got.kind).suppress_email
    assert classify.stops_chain(got.kind)

    quoted = verdict(f"> {text.replace(chr(10), ' ')}")
    assert quoted.kind is ReplyKind.HUMAN
    assert not outcome.decide(quoted.kind).suppress_email


@pytest.mark.parametrize(
    "text",
    [
        "Não quero me descadastrar.",
        "Désinscription svp, comment ça marche ?",
        "Graag afmelden voor de vergadering.",
        "Graag afmelden https://publisher.example/list",
    ],
)
def test_other_context_keeps_address(text: str) -> None:
    got = verdict(text)
    assert got.kind is ReplyKind.HUMAN
    assert not outcome.decide(got.kind).suppress_email


def test_list_footer_with_courtesy_keeps_address() -> None:
    got = verdict("Désinscription svp", headers={"List-Id": "list.publisher.example"})
    assert got.kind is ReplyKind.HUMAN
    assert not outcome.decide(got.kind).suppress_email


def test_short_team_followup_needs_service_context() -> None:
    followup = "Our team will respond soon."
    receipt = f"We have received your request. Ticket #87654. {followup}"
    got = verdict(receipt)
    assert got.kind is ReplyKind.AUTO_REPLY
    assert got.rule == "подтверждение заявки"
    assert got.reason == got.rule
    assert got.sign is None
    assert not classify.stops_chain(got.kind)

    for text in (followup, f"{receipt} Tuesday works for us."):
        human = verdict(text)
        assert human.kind is ReplyKind.HUMAN
        assert human.reason is None
        assert classify.stops_chain(human.kind)
