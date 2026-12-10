"""Потерянная платная постановка выдачи — в расход оценкой по цене сметы (слово владельца 30.11.2026).

Постановка, которая могла дойти, с #717 не повторяется, а её цены в ответе нет: провайдер мог
создать задачи и взять деньги. Адаптер пишет оценку строкой `estimated` (`usage_holds.estimate`)
и прибавляет её к `SerpWatch.lost_usd` до подъёма ошибки: отчёт продаж читает её в пути сбоя.
Отказ до работы (нет соединения, 429, 503, 4xx) и чтение результата — бесплатны, оценки нет.
"""

from __future__ import annotations

from collections.abc import Callable

import httpx
import pytest
from backend.features.serp.dataforseo import OPERATION, DataForSeoProvider, SerpError
from backend.features.serp.modes import SerpMode, serp_cost_usd
from backend.features.serp.protocol import SerpWatch
from tests.conftest import LostBook

Handler = Callable[[httpx.Request], httpx.Response]

#: После возможной доставки: обрыв или таймаут чтения, 5xx шлюза, кроме «занят, не начинал».
PAID_TROUBLES = [
    httpx.ReadTimeout("молчит"),
    httpx.RemoteProtocolError("оборвалось"),
    500,
    502,
    504,
]
#: До работы провайдера: соединения не было, частота, «занят», ключ, деньги на счёте.
FREE_TROUBLES = [httpx.ConnectError("нет связи"), 429, 503, 401, 402]


def _provider(
    handler: Handler,
    *,
    mode: SerpMode = SerpMode.STANDARD,
    sandbox: bool = False,
    operation: str = OPERATION,
) -> DataForSeoProvider:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="https://dfs")
    return DataForSeoProvider(
        client, sandbox=sandbox, login="l", password="p", mode=mode, operation=operation
    )


def _failing(trouble: Exception | int) -> Handler:
    def answer(request: httpx.Request) -> httpx.Response:
        if isinstance(trouble, Exception):
            raise trouble
        return httpx.Response(trouble, text="шлюз")

    return answer


class TestAQueuedPost:
    @pytest.mark.parametrize("trouble", PAID_TROUBLES, ids=str)
    async def test_is_estimated_once_into_the_journal_and_the_watch(
        self, trouble: Exception | int, lost_estimates: LostBook
    ) -> None:
        watch = SerpWatch()

        with pytest.raises(SerpError) as caught:
            await _provider(_failing(trouble)).search(
                ["один", "два", "три"], "us", depth_pages=2, watch=watch
            )

        usd = serp_cost_usd(3, 2, SerpMode.STANDARD)
        assert caught.value.lost
        assert lost_estimates.rows == [
            {"operation": "serp_search", "units": None, "amount_usd": usd, "stage": None}
        ]
        assert watch.lost_usd == usd

    async def test_the_operation_is_the_callers(self, lost_estimates: LostBook) -> None:
        with pytest.raises(SerpError):
            await _provider(_failing(500), operation="sales_serp").search(["к"], "us")

        assert [row["operation"] for row in lost_estimates.rows] == ["sales_serp"]

    async def test_an_offset_costs_only_the_bought_pages(self, lost_estimates: LostBook) -> None:
        watch = SerpWatch()

        with pytest.raises(SerpError):
            await _provider(_failing(502)).search(
                ["к"], "us", depth_pages=5, start_page=4, watch=watch
            )

        assert watch.lost_usd == serp_cost_usd(1, 2, SerpMode.STANDARD)

    async def test_an_unreadable_answer_is_estimated(self, lost_estimates: LostBook) -> None:
        def page(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, text="<html>шлюз</html>")

        with pytest.raises(SerpError) as caught:
            await _provider(page).search(["к"], "us")

        assert caught.value.lost
        assert len(lost_estimates.rows) == 1

    @pytest.mark.parametrize("trouble", FREE_TROUBLES, ids=str)
    async def test_a_refusal_before_work_is_not_estimated(
        self, trouble: Exception | int, lost_estimates: LostBook
    ) -> None:
        watch = SerpWatch()

        with pytest.raises(SerpError) as caught:
            await _provider(_failing(trouble)).search(["к"], "us", watch=watch)

        assert not caught.value.lost
        assert (lost_estimates.rows, watch.lost_usd) == ([], 0.0)

    async def test_the_sandbox_is_free(self, lost_estimates: LostBook) -> None:
        with pytest.raises(SerpError):
            await _provider(_failing(500), sandbox=True).search(["к"], "us")

        assert lost_estimates.rows == []


class TestALivePost:
    async def test_each_lost_keyword_is_estimated(self, lost_estimates: LostBook) -> None:
        watch = SerpWatch()

        out = await _provider(_failing(httpx.ReadTimeout("молчит")), mode=SerpMode.LIVE).search(
            ["один", "два"], "us", watch=watch
        )

        assert out == {}
        assert watch.lost_usd == pytest.approx(2 * serp_cost_usd(1, 1, SerpMode.LIVE))
        assert [row["amount_usd"] for row in lost_estimates.rows] == [
            serp_cost_usd(1, 1, SerpMode.LIVE)
        ] * 2


async def test_a_free_read_is_not_estimated(lost_estimates: LostBook) -> None:
    with pytest.raises(SerpError) as caught:
        await _provider(_failing(500)).balance()

    assert not caught.value.lost
    assert lost_estimates.rows == []
