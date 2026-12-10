"""Вид ответа продаж на тарифе Flex (`reply_tier`, 01.12.2026): в работе — обычный, Flex — по константе; разбор не встаёт.

Запрос в работе — с `service_tier: flex`; Flex занят и после повторов с паузой, до провайдера не дошли или
ответа нет в срок клиента — тот же запрос обычным тарифом, и ответ разобран. «Нет кредитов» — без повторов и
без отката: обычный тариф его не исправит. Обычный тариф — тело, как было (без Flex).

Модель — подставным транспортом (`httpx.MockTransport`), паузы Flex — подменой `segment_tier._sleep`.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from backend.features.sales import reply_tier, segment_tier
from backend.features.sales.reply_kind import KindClient, KindFound, SalesKind, Unanswered
from backend.features.sales.segment_tier import JudgeTier
from tests.test_sales_reply_kind import KEY, says

TEXT = "Сколько стоит аудит?"
FORM = says(kind="question", confidence=0.91, quote=TEXT)
#: 429 «нет мощности» — как у Flex судьи сбора базы (`test_sales_segment_flex.BUSY_BODY`).
BUSY = {"error": {"message": "Resource unavailable", "type": "server_error", "code": None}}
BROKE = {
    "error": {
        "message": "You exceeded your current quota",
        "type": "insufficient_quota",
        "code": "insufficient_quota",
    }
}


@pytest.fixture
def pauses(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Паузы повторов Flex — записью, без сна."""
    seen: list[float] = []

    async def asleep(seconds: float) -> None:
        seen.append(seconds)

    monkeypatch.setattr(segment_tier, "_sleep", asleep)
    return seen


class Model:
    """Подставная модель: запрос Flex получает `flex` (код ответа, «network» или «timeout»), обычный —
    форму вида. Тела запросов — для проверки тарифа."""

    def __init__(self, flex: int | str = 200, *, refused: dict[str, Any] | None = None) -> None:
        self.flex, self.refused = flex, refused or BUSY
        self.bodies: list[dict[str, Any]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.bodies.append(body)
        if body.get("service_tier") == segment_tier.FLEX_SERVICE_TIER and self.flex != 200:
            if self.flex == "network":
                raise httpx.ConnectError("нет соединения", request=request)
            if self.flex == "timeout":
                raise httpx.ReadTimeout("ответа нет", request=request)
            return httpx.Response(int(self.flex), json=self.refused, request=request)
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": FORM}}], "usage": {"total_tokens": 77}},
            request=request,
        )

    @property
    def tiers(self) -> list[str | None]:
        return [body.get("service_tier") for body in self.bodies]


async def classified(model: Model, tier: JudgeTier | None = None) -> KindFound | Unanswered:
    kinds = KindClient(
        httpx.AsyncClient(transport=httpx.MockTransport(model)), api_key=KEY, tier=tier
    )
    try:
        return await kinds.classify(text=TEXT, subject="Re: аудит")
    finally:
        await kinds.aclose()


def test_the_working_tier_is_standard() -> None:
    """В работе — обычный тариф (решение владельца 01.12): Flex включается константой `reply_tier.TIER`."""
    assert reply_tier.TIER is JudgeTier.STANDARD


async def test_a_reply_is_sorted_on_flex(pauses: list[float]) -> None:
    model = Model()

    found = await classified(model, JudgeTier.FLEX)

    assert isinstance(found, KindFound)
    assert found.kind is SalesKind.QUESTION
    assert (model.tiers, pauses) == ([segment_tier.FLEX_SERVICE_TIER], [])


async def test_a_busy_flex_falls_back_to_the_standard_tier_after_its_retries(
    pauses: list[float],
) -> None:
    """Занят и после повторов с паузой — тот же запрос обычным тарифом; ответ разобран."""
    model = Model(429)

    found = await classified(model, JudgeTier.FLEX)

    assert isinstance(found, KindFound)
    assert found.kind is SalesKind.QUESTION
    assert model.tiers[-1] != segment_tier.FLEX_SERVICE_TIER, "последний запрос — обычным тарифом"
    assert set(model.tiers[:-1]) == {segment_tier.FLEX_SERVICE_TIER}
    assert len(pauses) == segment_tier.FLEX_RETRIES


@pytest.mark.parametrize("failure", ["network", "timeout"])
async def test_flex_that_is_unreachable_or_silent_falls_back_to_the_standard_tier(
    pauses: list[float], failure: str
) -> None:
    """До провайдера не дошли или ответа нет в срок клиента — тот же запрос обычным тарифом."""
    model = Model(failure)

    found = await classified(model, JudgeTier.FLEX)

    assert isinstance(found, KindFound)
    assert found.kind is SalesKind.QUESTION
    assert model.tiers[-1] != segment_tier.FLEX_SERVICE_TIER
    assert segment_tier.FLEX_SERVICE_TIER in model.tiers


async def test_no_credits_on_flex_is_not_retried_and_does_not_fall_back(
    pauses: list[float],
) -> None:
    """«Нет кредитов» — не мощность: ни повторов, ни обычного тарифа — ответ ждёт человека."""
    model = Model(429, refused=BROKE)

    found = await classified(model, JudgeTier.FLEX)

    assert isinstance(found, Unanswered)
    assert (model.tiers, pauses) == ([segment_tier.FLEX_SERVICE_TIER], [])


async def test_the_working_tier_body_is_not_flex(pauses: list[float]) -> None:
    """Тариф работы (без `tier`) — обычный: тело без Flex, повторов Flex нет."""
    model = Model()

    found = await classified(model)

    assert isinstance(found, KindFound)
    assert found.kind is SalesKind.QUESTION
    assert len(model.tiers) == 1
    assert model.tiers[0] != segment_tier.FLEX_SERVICE_TIER
    assert pauses == []
