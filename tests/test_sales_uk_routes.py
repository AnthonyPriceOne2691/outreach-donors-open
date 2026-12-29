"""Исходы английских ответов продаж на синтетических данных. Без отправки."""

from __future__ import annotations

from backend.config import sales as cfg
from backend.features.sales.reply_kind import KindFound, SalesKind
from backend.features.sales.reply_routes import DRAFTED, Route, decide


def test_reply_outcomes() -> None:
    phone = ("555-0100",)
    cases = (
        (
            KindFound(
                SalesKind.NOT_INTERESTED,
                confidence=1.0,
                quote="We are not interested.",
                phones=phone,
            ),
            Route.CLOSED,
            False,
            "не интересно",
        ),
        (
            KindFound(
                SalesKind.NOT_NOW,
                confidence=1.0,
                quote="Please get back to us next quarter.",
                phones=phone,
            ),
            Route.CLOSED,
            False,
            "не сейчас",
        ),
        (
            KindFound(
                SalesKind.UNSUBSCRIBE,
                confidence=1.0,
                quote="Please remove us from your mailing list.",
                phones=phone,
            ),
            Route.UNSUBSCRIBE,
            False,
            "просит не писать",
        ),
        (
            KindFound(
                SalesKind.REFERRAL,
                confidence=1.0,
                quote="Please contact our colleague at team@example.test.",
                contact="team@example.test",
            ),
            Route.REFERRAL,
            False,
            "назвал другого человека",
        ),
        (
            KindFound(SalesKind.PARSE_FAILED, notes=("ответ модели не разобран",)),
            Route.MANUAL,
            True,
            "решает человек",
        ),
    )
    for found, route, waits, reason in cases:
        decision = decide(found, threshold=cfg.REPLY_CONFIDENCE)
        assert decision.route is route, found.kind
        assert decision.waits is waits, found.kind
        assert reason in decision.reason, found.kind
        assert decision.route not in DRAFTED, found.kind
