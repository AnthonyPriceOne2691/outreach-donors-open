"""Вызов модели, который мог дойти, не повторяется вслепую и не бесплатен (слово владельца 28.11.2026).

Таймаут чтения, обрыв посреди ответа и 5xx посредника случаются, когда запрос уже дошёл: провайдер
мог досчитать ответ и взять деньги. До 28.11 такой вызов повторялся до трёх раз, и ни одна попытка
без ответа не попадала в расход — дневной потолок модели видел меньше, чем потрачено. Теперь до
вызова пишется резерв худшего случая, после — расчёт: снять резерв или оставить оценкой.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any

import httpx
import pytest
from backend.config import llm as llm_cfg
from backend.features.core import usage
from backend.features.core.domain import Stage
from backend.shared import llm_spend
from backend.shared.llm import (
    API_URL,
    ATTEMPTS,
    CALL_ID_HEADER,
    CALL_OVERHEAD_TOKENS,
    HOLD_MARGIN_SEC,
    UNCAPPED_OUTPUT_TOKENS,
    Refusal,
    RefusalKind,
    deadline_sec,
    post_chat,
    tiered,
    worst_tokens,
)
from backend.shared.net.retry import (
    MAX_DELAY_SEC,
    link_words,
    maybe_delivered,
    resendable,
    unpaid,
    unstarted,
    with_retries,
)
from tests.conftest import HoldBook

PAYLOAD: dict[str, Any] = {
    "model": "gpt-6-luna",
    "messages": [{"role": "user", "content": "Оцени площадку по тексту главной"}],
    "max_completion_tokens": 900,
}
OPERATION = "site_judge"

#: Соединение было, а ответа нет: запрос мог дойти и быть оплачен.
DROPPED = [
    httpx.ReadTimeout("ответа не дождались"),
    httpx.ReadError("соединение сброшено"),
    httpx.RemoteProtocolError("Server disconnected without sending a response."),
    httpx.WriteTimeout("тело не дописано"),
    httpx.WriteError("тело не дописано"),
]
#: Соединения не было: запрос точно не ушёл.
NO_LINE = [
    httpx.ConnectError("нет соединения"),
    httpx.ConnectTimeout("соединение не установлено"),
    httpx.PoolTimeout("все соединения заняты"),
]


def _name(error: object) -> str:
    return type(error).__name__ if isinstance(error, Exception) else str(error)


def _ok() -> httpx.Response:
    body = {"choices": [{"message": {"content": "ok"}}], "usage": {"total_tokens": 42}}
    return httpx.Response(200, json=body)


def _refused(status: int, message: str = "отказ провайдера") -> httpx.Response:
    return httpx.Response(status, json={"error": {"message": message, "type": "invalid_request"}})


class Provider:
    """Провайдер по сценарию: каждый вызов — следующий исход (исключение или ответ), последний
    повторяется. Заголовки каждого вызова запоминаются."""

    def __init__(self, *outcomes: Exception | httpx.Response) -> None:
        self.outcomes = outcomes
        self.headers: list[dict[str, str]] = []

    async def post(self, url: str, *, headers: dict[str, str], json: object) -> httpx.Response:
        self.headers.append(headers)
        outcome = self.outcomes[min(len(self.headers), len(self.outcomes)) - 1]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    @property
    def calls(self) -> int:
        return len(self.headers)


async def _call(provider: Provider, **kwargs: Any) -> dict[str, Any] | Refusal:
    return await post_chat(
        provider,  # type: ignore[arg-type]
        api_key=kwargs.pop("api_key", "sk-test"),
        payload=kwargs.pop("payload", PAYLOAD),
        topic="проверка",
        operation=OPERATION,
    )


class TestALostAnswer:
    @pytest.mark.parametrize("error", DROPPED, ids=_name)
    async def test_is_not_repeated_and_its_reserve_stays_an_estimate(
        self, error: httpx.HTTPError, model_holds: HoldBook
    ) -> None:
        provider = Provider(error)

        answer = await _call(provider)

        assert provider.calls == 1
        assert isinstance(answer, Refusal)
        assert answer.lost
        assert answer.kind is RefusalKind.LOST
        assert not answer.permanent
        assert answer.tokens == worst_tokens(PAYLOAD)
        assert "мог быть оплачен" in str(answer)
        [kept] = model_holds.kept()
        assert (kept.operation, kept.tokens, kept.model) == (OPERATION, answer.tokens, "gpt-6-luna")
        assert model_holds.open() == []

    @pytest.mark.parametrize("error", NO_LINE, ids=_name)
    async def test_no_connection_is_repeated_and_costs_nothing(
        self, error: httpx.HTTPError, model_holds: HoldBook
    ) -> None:
        provider = Provider(error)

        answer = await _call(provider)

        assert provider.calls == ATTEMPTS
        assert isinstance(answer, Refusal)
        assert answer.kind is RefusalKind.NETWORK
        assert answer.tokens == 0
        assert model_holds.kept() == []
        assert model_holds.open() == []


class TestTheProviderAnswers:
    async def test_an_answer_turns_its_reserve_into_the_bill(self, model_holds: HoldBook) -> None:
        answer = await _call(Provider(_ok()))

        assert isinstance(answer, dict)
        assert list(model_holds.states.values()) == ["fact"]
        assert model_holds.spent() == 42

    async def test_the_bill_carries_the_run_and_stage_of_the_call_area(
        self, model_holds: HoldBook
    ) -> None:
        with llm_spend.scope(run_id=7), llm_spend.scope(stage=Stage.ADVERTISERS):
            await _call(Provider(_ok()))
        await _call(Provider(_ok()))

        bills = [(run_id, stage) for _, _, run_id, stage in model_holds.facts()]
        assert bills == [(7, Stage.ADVERTISERS), (None, None)]

    async def test_a_cap_refusal_of_the_ledger_reaches_the_caller_without_a_call(
        self, model_holds: HoldBook
    ) -> None:
        model_holds.refuse = "не хватает лимита раздела «Аутрич» на сегодня"
        provider = Provider(_ok())

        with pytest.raises(usage.LlmCapExceededError, match="Аутрич"):
            await _call(provider)
        assert provider.calls == 0

    @pytest.mark.parametrize("status", [429, 503])
    async def test_rate_and_overload_are_repeated_and_free(
        self, status: int, model_holds: HoldBook
    ) -> None:
        provider = Provider(_refused(status, "Rate limit reached for requests"), _ok())

        answer = await _call(provider)

        assert isinstance(answer, dict)
        assert provider.calls == 2
        assert model_holds.kept() == []

    @pytest.mark.parametrize("status", [500, 502, 504, 418, 520])
    async def test_a_server_error_or_an_unknown_code_is_not_repeated_and_stays_an_estimate(
        self, status: int, model_holds: HoldBook
    ) -> None:
        """5xx отдаёт и посредник, когда запрос уже дошёл до модели; незнакомый код — тоже
        оценка: переучёт только раньше остановит работу, недоучёт пропустит трату."""
        provider = Provider(_refused(status), _ok())

        answer = await _call(provider)

        assert provider.calls == 1
        assert isinstance(answer, Refusal)
        assert answer.status == status
        assert answer.tokens == worst_tokens(PAYLOAD)
        assert len(model_holds.kept()) == 1

    @pytest.mark.parametrize("status", [400, 401, 402, 403, 404, 413, 422])
    async def test_a_refusal_before_the_model_worked_is_free(
        self, status: int, model_holds: HoldBook
    ) -> None:
        answer = await _call(Provider(_refused(status)))

        assert isinstance(answer, Refusal)
        assert answer.tokens == 0
        assert model_holds.kept() == []
        assert model_holds.open() == []

    async def test_running_out_of_the_output_cap_is_paid(self, model_holds: HoldBook) -> None:
        """«Упёрлась в потолок вывода» — модель отработала до потолка: рассуждение оплачено."""
        message = (
            "Could not finish the message because max_tokens or model output limit was reached"
        )

        answer = await _call(Provider(_refused(400, message)))

        assert isinstance(answer, Refusal)
        assert answer.tokens == worst_tokens(PAYLOAD)
        assert len(model_holds.kept()) == 1

    async def test_an_answer_we_cannot_read_is_paid(self, model_holds: HoldBook) -> None:
        answer = await _call(Provider(httpx.Response(200, text="<html>шлюз</html>")))

        assert isinstance(answer, Refusal)
        assert answer.kind is RefusalKind.FORMAT
        assert len(model_holds.kept()) == 1


class TestTheCallMark:
    async def test_one_mark_goes_with_every_attempt_and_into_the_reserve(
        self, model_holds: HoldBook
    ) -> None:
        provider = Provider(_refused(429, "Rate limit reached"), _ok())

        await _call(provider)

        marks = {headers[CALL_ID_HEADER] for headers in provider.headers}
        [hold] = model_holds.holds.values()
        assert marks == {hold.call_id}
        assert re.fullmatch(r"od-[0-9a-f]{32}", hold.call_id)


class TestNoLedgerNoCall:
    async def test_without_a_ledger_the_model_is_not_called(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(llm_spend, "_ledger", [])
        provider = Provider(_ok())

        answer = await _call(provider)

        assert provider.calls == 0
        assert isinstance(answer, Refusal)
        assert answer.kind is RefusalKind.LEDGER
        assert answer.permanent
        assert str(answer).endswith(llm_spend.NO_LEDGER)

    async def test_a_reserve_that_did_not_land_means_no_call(self, model_holds: HoldBook) -> None:
        model_holds.down = True
        provider = Provider(_ok())

        answer = await _call(provider)

        assert provider.calls == 0
        assert isinstance(answer, Refusal)
        assert answer.kind is RefusalKind.LEDGER
        assert not answer.permanent

    async def test_an_unusable_key_reserves_nothing(self, model_holds: HoldBook) -> None:
        answer = await _call(Provider(_ok()), api_key="  ")

        assert isinstance(answer, Refusal)
        assert answer.kind is RefusalKind.LOCAL
        assert model_holds.holds == {}

    async def test_a_settlement_that_failed_is_left_to_the_sweeper(
        self,
        model_holds: HoldBook,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        async def broken(_hold_id: int) -> None:
            raise ConnectionRefusedError("база легла после вызова")

        monkeypatch.setattr(model_holds, "keep", broken)

        with caplog.at_level(logging.ERROR, logger="backend.shared.llm_spend"):
            answer = await _call(Provider(httpx.ReadTimeout("молчит")))

        assert isinstance(answer, Refusal)
        assert answer.lost
        assert len(model_holds.open()) == 1
        assert "сторож переведёт его в оценку" in caplog.text


class TestTheWorstCase:
    def test_it_is_the_sent_body_in_bytes_plus_overhead_and_the_output_cap(self) -> None:
        sent = httpx.Request("POST", API_URL, json=tiered(PAYLOAD)).content

        assert worst_tokens(PAYLOAD) == len(sent) + CALL_OVERHEAD_TOKENS + 900

    def test_a_cyrillic_letter_counts_at_least_as_its_two_bytes(self) -> None:
        """Токен не короче байта — граница сверху для любого языка, а не догадка по буквам."""
        payload = {**PAYLOAD, "messages": [{"role": "user", "content": "я" * 1000}]}

        assert worst_tokens(payload) >= 2 * 1000 + 900

    def test_a_plain_model_cap_and_several_answers(self) -> None:
        payload = {"model": "gpt-4.1-mini", "messages": [], "max_tokens": 300, "n": 2}
        sent = httpx.Request("POST", API_URL, json=tiered(payload)).content

        assert worst_tokens(payload) == len(sent) + CALL_OVERHEAD_TOKENS + 600

    def test_a_call_without_a_cap_takes_the_longest_answer(self) -> None:
        payload = {"model": "gpt-6-luna", "messages": []}

        assert worst_tokens(payload) > UNCAPPED_OUTPUT_TOKENS

    def test_nothing_is_sent_by_reference(self) -> None:
        """Ловушка: граница по байтам держится, пока ввод идёт текстом. Картинка, файл или прежний
        ответ ссылкой стоят больше своих байт — появились в запросах модели, пересчитайте
        `llm.worst_tokens`, прежде чем снимать эту проверку."""
        by_reference = re.compile(
            r"""["'](image_url|input_file|file_id|previous_response_id)["']"""
        )
        backend = Path(__file__).resolve().parents[1] / "backend"
        found = [
            f"{path.relative_to(backend)}:{number}"
            for path in backend.rglob("*.py")
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
            if by_reference.search(line)
        ]

        assert found == []


class TestTheDeadline:
    def test_every_attempt_to_its_limits_plus_the_pauses_and_a_margin(self) -> None:
        http = httpx.AsyncClient(timeout=10.0)

        assert deadline_sec(http) == ATTEMPTS * 40.0 + (ATTEMPTS - 1) * (MAX_DELAY_SEC + 0.5) + (
            HOLD_MARGIN_SEC
        )

    def test_a_client_without_limits_takes_four_model_timeouts(self) -> None:
        expected = ATTEMPTS * 4 * llm_cfg.TIMEOUT_S + (ATTEMPTS - 1) * (MAX_DELAY_SEC + 0.5)

        assert deadline_sec(Provider()) == expected + HOLD_MARGIN_SEC  # type: ignore[arg-type]


class TestTheRetries:
    async def test_a_paid_call_raises_a_possibly_delivered_error_at_once(self) -> None:
        calls: list[int] = []

        async def call() -> httpx.Response:
            calls.append(1)
            raise httpx.ReadTimeout("молчит")

        with pytest.raises(httpx.ReadTimeout):
            await with_retries(call, attempts=3, topic="проверка", retry_error=unpaid)

        assert calls == [1]

    async def test_a_paid_call_still_repeats_when_there_was_no_connection(self) -> None:
        calls: list[int] = []

        async def call() -> httpx.Response:
            calls.append(1)
            if len(calls) < 3:
                raise httpx.ConnectError("нет соединения")
            return httpx.Response(200)

        response = await with_retries(call, attempts=3, topic="проверка", retry_error=unpaid)

        assert response.status_code == 200
        assert calls == [1, 1, 1]

    async def test_by_default_a_dropped_answer_is_not_repeated(self) -> None:
        """Умолчание безопасное (слово владельца 30.11.2026): новый платный клиент не может забыть."""
        calls: list[int] = []

        async def call() -> httpx.Response:
            calls.append(1)
            raise httpx.ReadTimeout("молчит")

        with pytest.raises(httpx.ReadTimeout):
            await with_retries(call, attempts=3, topic="проверка")

        assert calls == [1]

    async def test_a_free_read_names_its_repeat(self) -> None:
        """Чтение готового результата ничего не стоит — его повтор назван явно (`resendable`)."""
        calls: list[int] = []

        async def call() -> httpx.Response:
            calls.append(1)
            raise httpx.ReadTimeout("молчит")

        with pytest.raises(httpx.ReadTimeout):
            await with_retries(call, attempts=3, topic="проверка", retry_error=resendable)

        assert calls == [1, 1, 1]

    @pytest.mark.parametrize("status", [500, 502, 504])
    async def test_a_paid_call_does_not_repeat_a_gateway_error(self, status: int) -> None:
        seen: list[int] = []

        async def call() -> httpx.Response:
            seen.append(status)
            return httpx.Response(status)

        response = await with_retries(call, attempts=3, topic="проверка", retry_when=unstarted)

        assert (response.status_code, seen) == (status, [status])

    @pytest.mark.parametrize("status", [429, 503])
    async def test_a_paid_call_repeats_rate_and_overload(self, status: int) -> None:
        seen: list[int] = []

        async def call() -> httpx.Response:
            seen.append(status)
            return httpx.Response(status if len(seen) == 1 else 200)

        response = await with_retries(call, attempts=3, topic="проверка", retry_when=unstarted)

        assert response.status_code == 200
        assert len(seen) == 2

    @pytest.mark.parametrize("error", DROPPED, ids=_name)
    def test_a_dropped_answer_may_have_been_delivered(self, error: httpx.HTTPError) -> None:
        assert maybe_delivered(error)
        assert not unpaid(error)

    @pytest.mark.parametrize("error", NO_LINE, ids=_name)
    def test_no_connection_was_not_delivered(self, error: httpx.HTTPError) -> None:
        assert not maybe_delivered(error)
        assert unpaid(error)

    def test_the_words_say_whether_the_request_may_have_arrived(self) -> None:
        """«Сеть не дошла» — только когда соединения не было: после обрыва запрос мог дойти."""
        assert (
            link_words(httpx.ReadTimeout("молчит"))
            == "ответ провайдера не пришёл, запрос мог дойти"
        )
        assert link_words(httpx.ConnectError("нет сети")) == "сеть до провайдера не дошла"

    def test_a_request_we_could_not_build_was_not_delivered(self) -> None:
        error = httpx.LocalProtocolError("Illegal header value b'Bearer '")

        assert not maybe_delivered(error)
        assert not unpaid(error)


class TestTheLedgerHook:
    def test_attach_and_detach(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(llm_spend, "_ledger", [])

        llm_spend.attach(HoldBook())
        assert llm_spend.attached()
        llm_spend.detach()
        assert not llm_spend.attached()

    async def test_a_settlement_without_a_reserve_does_nothing(self, model_holds: HoldBook) -> None:
        await llm_spend.release(llm_spend.Ticket(None, "нет резерва"))
        await llm_spend.keep(llm_spend.Ticket(None, "нет резерва"))

        assert model_holds.states == {}
