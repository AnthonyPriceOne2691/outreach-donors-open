"""Отписка применяется только к самостоятельной просьбе автора ответа."""

from __future__ import annotations

import pytest
from backend.features.core.domain import ReplyKind, Stage
from backend.features.replies import classify, outcome, phrases
from backend.features.replies.inbound import Incoming

REQUESTS = {
    "en": "Please unsubscribe me from your list.",
    "de": "Bitte entfernen Sie mich aus Ihrem Verteiler.",
    "fr": "Ne me contactez plus.",
    "es": "No me escriban más.",
    "it": "Non scrivetemi più.",
    "pt": "Não me envie mais emails.",
    "nl": "Stuur mij geen berichten meer.",
    "pl": "Proszę wypisać mnie z listy.",
    "ru": "Отпишите меня от рассылки.",
}


def _letter(text: str, headers: dict[str, str] | None = None) -> Incoming:
    return Incoming(
        message_id="<answer@publisher.example>",
        to=("inbox@sender.example",),
        from_email="editor@publisher.example",
        subject="Re: Publication terms",
        text=text,
        headers=headers or {},
    )


@pytest.mark.parametrize(
    "text",
    [
        "> Unsubscribe",
        "> Please unsubscribe me from your list.",
        "On Monday, Example wrote:\n> Reply unsubscribe to opt out.",
        "From: Example\nSent: Monday\nPlease unsubscribe me.",
        "please don't unsubscribe me",
        "Please don’t unsubscribe me.",
        "Please do not\nunsubscribe me.",
        "I didn't ask you to unsubscribe me.",
        "I didn’t ask you to\nunsubscribe me.",
        "I did not ask that you unsubscribe me.",
        "I didn’t ask that you\nunsubscribe me.",
        "We never requested that you remove us from your list.",
        "I did not ask you unsubscribe me.",
        "I never requested that you should unsubscribe me.",
        "We did not request that you keep us subscribed and never asked you to remove us.",
        "I don't want you to unsubscribe me.",
        "I never asked you to remove me from your list.",
        "Where is the unsubscribe button?",
        "Did you unsubscribe me?",
        "How do I unsubscribe?",
        "Как отписаться?",
        "Подскажите, как\nотписаться от рассылки?",
        "The word unsubscribe is missing.",
        "Отпишите, когда выйдет статья",
        "отпишитесь, как будет готово",
        "Отпишите, пожалуйста, когда будет готов макет.",
        "Не отпишите меня от рассылки.",
        "Не хочу отписаться.",
        "Please send the draft.\n\n> Unsubscribe",
        "> Unsubscribe\nThe draft is ready.",
        "Click here to unsubscribe https://publisher.example/list",
        "Thank you.\n-- \nUnsubscribe",
    ],
)
def test_live_reply_does_not_suppress_address(text: str) -> None:
    got = classify.classify(_letter(text))
    assert got.kind is ReplyKind.HUMAN, got.rule
    assert got.reason is None
    assert classify.stops_chain(got.kind)
    for stage in Stage:
        decision = outcome.decide(got.kind, stage=stage)
        assert decision.stop_chain
        assert decision.needs_review
        assert not decision.suppress_email
        assert not decision.mark_contact_dead


def test_requests_cover_all_languages() -> None:
    assert set(REQUESTS) == set(phrases.LANGUAGES)


@pytest.mark.parametrize("lang", phrases.LANGUAGES)
def test_real_request_still_suppresses_address(lang: str) -> None:
    request = REQUESTS[lang]
    for text in (request, f"{request}\n\n> Original offer", f"> Original offer\n{request}"):
        got = classify.classify(_letter(text))
        assert got.kind is ReplyKind.UNSUBSCRIBE, got.rule
        assert got.rule == "отписка в тексте"
        for stage in Stage:
            decision = outcome.decide(got.kind, stage=stage)
            assert decision.stop_chain
            assert decision.suppress_email
            assert not decision.mark_contact_dead


@pytest.mark.parametrize(
    "text",
    [
        "Unsubscribe",
        "Unsubscribe!",
        "Unsubscribe, please.",
        "Please unsubscribe me.",
        "If possible, please unsubscribe me.",
        "I can't find the link, please unsubscribe me.",
        "Не вижу ссылки, отпишите меня от рассылки.",
        "Как отписаться? Больше не пишите мне.",
        "Don't contact me again.",
        "Please remove me from your mailing list.",
        "Больше не пишите мне.",
        "Отпишите меня, пожалуйста.",
        "Where is the unsubscribe button? Please remove me from your list.",
        "Please don't unsubscribe me. Stop emailing me.",
        "I didn't ask you to unsubscribe me. Please unsubscribe me now.",
        "I did not ask that you unsubscribe me. Please unsubscribe me now.",
        "I never asked that you remove me, but please stop emailing me now.",
        "I request that you unsubscribe me.",
        "I never asked you to remove me, but please stop emailing me now.",
        "> First question\nPlease unsubscribe me.\n> Second question",
    ],
)
def test_standalone_request_survives_context(text: str) -> None:
    got = classify.classify(_letter(text))
    assert got.kind is ReplyKind.UNSUBSCRIBE, got.rule
    assert outcome.decide(got.kind).suppress_email


@pytest.mark.parametrize("header", ["List-Id", "List-Unsubscribe"])
def test_list_footer_is_not_an_author_request(header: str) -> None:
    headers = {header: "list.publisher.example"}
    word = classify.classify(_letter("Unsubscribe", headers))
    assert word.kind is ReplyKind.HUMAN
    assert not outcome.decide(word.kind).suppress_email
    explicit = classify.classify(_letter("Please unsubscribe me.", headers))
    assert explicit.kind is ReplyKind.UNSUBSCRIBE
    assert outcome.decide(explicit.kind).suppress_email
