"""Вид ответа рекламодателя моделью (`replies/advertiser_reply.py`, 01.12.2026).

Проверяется: отказ ставит код — вид «отказ», уверенность не ниже порога и дословная цитата; без
любого из трёх отказа нет; невидимые знаки в письме цитату не ломают; чужой вид и ответ не по форме —
словами; запрос — ответ данными в обёртке, адреса и имена метками, счёт своей операцией; без ключа и
при отказе провайдера — «спросить снова», а не решение.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from backend.features.replies import advertiser_reply
from backend.features.replies.advertiser_reply import Kind, ReplyKindClient, judged
from tests.model_bills import HoldBook

KEY = "test-key"
REFUSAL = "Thank you. At the moment we are not considering such proposals."
QUOTE = "At the moment we are not considering such proposals"


def _answer(kind: str, *, quote: str | None = QUOTE, confidence: Any = 0.97) -> str:
    return json.dumps({"kind": kind, "quote": quote, "confidence": confidence})


class TestJudged:
    def test_a_sure_refusal_with_the_words_of_the_reply_refuses(self) -> None:
        read = judged(_answer("refusal"), REFUSAL, model="gpt-6-luna", tokens=310)

        assert read.kind is Kind.REFUSAL
        assert read.refuses is True
        assert read.trouble is None
        assert read.quote == QUOTE
        assert read.tokens == 310
        assert read.snapshot == {
            "kind": "refusal",
            "confidence": 0.97,
            "quote": QUOTE,
            "prompt_version": advertiser_reply.PROMPT_VERSION,
            "model": "gpt-6-luna",
        }

    def test_an_unsure_refusal_waits_for_a_human(self) -> None:
        read = judged(_answer("refusal", confidence=0.85), REFUSAL, model="m")

        assert read.kind is Kind.REFUSAL
        assert read.refuses is False
        assert read.trouble == "модель не уверена, что это отказ (85%)"

    def test_a_quote_not_in_the_reply_is_not_kept_and_does_not_refuse(self) -> None:
        read = judged(_answer("refusal", quote="we hate your offer"), REFUSAL, model="m")

        assert read.refuses is False
        assert read.quote is None
        assert "quote" not in read.snapshot
        assert read.trouble == "модель не привела дословных слов ответа"

    def test_invisible_marks_in_the_reply_do_not_break_the_quote(self) -> None:
        text = REFUSAL.replace("considering", "consi\u200bdering").replace("such", "su\ufeffch")

        assert judged(_answer("refusal"), text, model="m").refuses is True

    def test_other_kinds_are_labels_and_never_refuse(self) -> None:
        text = "Hello, what would be the fee? We do not need it otherwise."
        read = judged(_answer("price_question", quote="what would be the fee?"), text, model="m")

        assert read.kind is Kind.PRICE_QUESTION
        assert read.refuses is False
        assert read.trouble is None

    @pytest.mark.parametrize("confidence", ["very sure", None, [1]])
    def test_confidence_that_is_not_a_number_is_not_sure(self, confidence: Any) -> None:
        read = judged(_answer("refusal", confidence=confidence), REFUSAL, model="m")

        assert read.confidence == 0.0
        assert read.refuses is False

    def test_an_unknown_kind_is_named_and_does_nothing(self) -> None:
        read = judged(_answer("maybe"), REFUSAL, model="m")

        assert read.kind is None
        assert read.refuses is False
        assert read.trouble == "модель назвала вид «maybe»"

    @pytest.mark.parametrize("content", ["not json", "[1, 2]", ""])
    def test_an_answer_out_of_form_is_unreadable(self, content: str) -> None:
        read = judged(content, REFUSAL, model="m")

        assert read.kind is None
        assert read.trouble == advertiser_reply.UNREADABLE
        assert read.retry is False


class Model:
    """Подставная модель: ответ — по тексту, который она видит; запросы — в `seen`."""

    def __init__(self, answer: Callable[[str], str] | None = None, status: int = 200) -> None:
        self.answer = answer or (lambda _text: _answer("refusal"))
        self.status = status
        self.seen: list[dict[str, Any]] = []
        self.http = httpx.AsyncClient(transport=httpx.MockTransport(self._handle))

    def _handle(self, request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        self.seen.append(payload)
        if self.status != 200:
            return httpx.Response(self.status, json={"error": {"message": "nope"}})
        content = self.answer(payload["messages"][1]["content"])
        body = {"choices": [{"message": {"content": content}}], "usage": {"total_tokens": 420}}
        return httpx.Response(200, json=body)

    def client(self, *, key: str = KEY) -> ReplyKindClient:
        return ReplyKindClient(self.http, api_key=key, model="gpt-6-luna")


class TestClient:
    async def test_the_reply_goes_as_data_with_addresses_and_names_hidden(
        self, model_holds: HoldBook
    ) -> None:
        model = Model()
        text = f"{REFUSAL} Write to partners@brand.test if anything. Anna Brown"

        read = await model.client().read(text, subject="Re: our offer", names=("Anna Brown",))

        assert read.refuses is True
        payload = model.seen[-1]
        assert payload["model"] == "gpt-6-luna"
        assert payload["response_format"] == {"type": "json_object"}
        user = payload["messages"][1]["content"]
        assert user.startswith(advertiser_reply.DATA_NOTE)
        assert "<<<EMAIL" in user
        assert "EMAIL>>>" in user
        assert "partners@brand.test" not in user
        assert "[address 1]" in user
        assert "Anna Brown" not in user
        assert [hold.operation for hold in model_holds.holds.values()] == ["reply_kind"]

    async def test_without_a_key_the_model_is_not_asked(self) -> None:
        model = Model()

        read = await model.client(key="").read(REFUSAL, subject="Re", names=())

        assert read.retry is True
        assert read.trouble == advertiser_reply.NO_KEY
        assert model.seen == []

    async def test_a_provider_refusal_means_ask_again(self) -> None:
        model = Model(status=401)

        read = await model.client().read(REFUSAL, subject="Re", names=())

        assert read.retry is True
        assert read.kind is None
        assert read.refuses is False
