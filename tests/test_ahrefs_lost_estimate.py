"""Потерянный ответ Ahrefs — в расход оценкой по смете (слово владельца 30.11.2026).

Ahrefs списывает запрос, ответ на который потерян, целиком (замер 30.10.2026), а заголовков цены
у такого запроса нет. До 30.11.2026 журнал не писал ничего, и кап юнитов не видел этой траты.
Теперь клиент сообщает цену по смете (`UnitsCost.lost_call`), а журнал кладёт её строкой
`estimated`: это оценка, а не счёт провайдера.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

import httpx
import pytest
from backend.features.ahrefs.client import AhrefsClient, AhrefsError, Response
from backend.features.ahrefs.refdomains import RefdomainsFilter
from backend.features.ahrefs.units import UnitsCost, UsageCollector, batch_units, by_country_cost
from backend.features.core.domain import Stage
from backend.features.core.models.ops import USAGE_ESTIMATED, USAGE_FACT, UsageRecordModel
from backend.features.crawl import big_sites
from backend.features.donors.collect import FULL_FIELDS, SCREEN_FIELDS
from backend.features.runs.repository import RunRepository
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

Call = Callable[[AhrefsClient], Awaitable[Response]]

#: Фильтр списка ссылающихся: DR, dofollow и спам — по единице, строка — единица: 4 юнита.
WHERE = RefdomainsFilter(min_dr=20, max_dr=80)

CALLS = [
    pytest.param(
        lambda c: c.batch_metrics(["example.com"], SCREEN_FIELDS),
        "batch_metrics",
        50,
        id="просев одного домена — минимум на запрос",
    ),
    pytest.param(
        lambda c: c.batch_metrics([f"site{i}.com" for i in range(100)], FULL_FIELDS),
        "batch_metrics",
        2_800,
        id="полные метрики ста доменов — 28 на домен",
    ),
    pytest.param(
        lambda c: c.metrics_by_country("example.com", "2026-11-01"),
        "by_country",
        55,
        id="пять стран",
    ),
    pytest.param(
        lambda c: c.serp_overview("best vpn", "us", "2026-11-01"),
        "serp",
        74,
        id="выдача",
    ),
    pytest.param(
        lambda c: c.refdomains("example.com", where=WHERE, limit=100),
        "refdomains",
        400,
        id="сто ссылающихся по 4",
    ),
]


async def _no_sleep(_seconds: float) -> None:
    return None


def _client(
    error: type[httpx.TransportError], spent: list[tuple[str, UnitsCost]] | None
) -> tuple[AhrefsClient, list[httpx.Request]]:
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        raise error("молчит", request=request)

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="https://api.test")
    sink = None if spent is None else lambda op, cost: spent.append((op, cost))
    return AhrefsClient(api_key="k", http=http, on_usage=sink), sent


class TestTheClient:
    @pytest.mark.parametrize(("call", "operation", "worst"), CALLS)
    async def test_reports_the_estimate_once_and_does_not_repeat(
        self, call: Call, operation: str, worst: int
    ) -> None:
        spent: list[tuple[str, UnitsCost]] = []
        client, sent = _client(httpx.ReadTimeout, spent)

        with pytest.raises(AhrefsError) as caught:
            await call(client)

        assert len(sent) == 1
        assert spent == [(operation, UnitsCost.lost_call(worst))]
        assert "ответ Ahrefs потерян" in str(caught.value)

    async def test_without_a_sink_still_refuses(self) -> None:
        client, sent = _client(httpx.RemoteProtocolError, None)

        with pytest.raises(AhrefsError):
            await client.batch_metrics(["example.com"], SCREEN_FIELDS)

        assert len(sent) == 1

    async def test_no_connection_is_not_an_estimate(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Соединения не было — запрос не ушёл и не оплачен: повтор, а не оценка."""
        monkeypatch.setattr("backend.features.ahrefs.client.asyncio.sleep", _no_sleep)
        spent: list[tuple[str, UnitsCost]] = []
        client, sent = _client(httpx.ConnectError, spent)

        with pytest.raises(AhrefsError):
            await client.metrics_by_country("example.com", "2026-11-01")

        assert len(sent) > 1
        assert spent == []


class TestThePrices:
    def test_a_lost_call_is_billed_at_the_estimate(self) -> None:
        cost = UnitsCost.lost_call(400)

        assert (cost.billable, cost.known, cost.was_free, cost.lost) == (400, True, False, True)

    def test_an_answer_is_not_lost(self) -> None:
        assert not UnitsCost.from_headers({"x-api-units-cost-total": "55"}).lost

    @pytest.mark.parametrize(
        ("columns", "units"),
        [
            (("domain_rating",), 2),
            (SCREEN_FIELDS, 2),
            (FULL_FIELDS, 28),
            (("url", "domain_rating", "never_measured"), 28),
        ],
    )
    def test_a_batch_domain_costs_its_estimate(self, columns: tuple[str, ...], units: int) -> None:
        assert batch_units(columns) == units

    @pytest.mark.parametrize(("top_n", "units"), [(1, 50), (5, 55), (10, 110)])
    def test_countries_cost_by_the_row(self, top_n: int, units: int) -> None:
        assert by_country_cost(top_n) == units


async def _estimates(session: AsyncSession) -> list[tuple[str, int, Stage | None]]:
    rows = await session.scalars(
        select(UsageRecordModel)
        .where(UsageRecordModel.state == USAGE_ESTIMATED)
        .order_by(UsageRecordModel.id)
    )
    return [(row.operation, row.units, row.stage) for row in rows]


class TestTheJournal:
    async def test_the_run_keeps_a_lost_answer_as_an_estimate(self, session: AsyncSession) -> None:
        runs = RunRepository(session)

        lost = await runs.record_usage(
            run_id=None,
            operation="batch_metrics",
            cost=UnitsCost.lost_call(2_800),
            stage=Stage.DONORS,
        )
        paid = await runs.record_usage(
            run_id=None, operation="batch_metrics", cost=UnitsCost(55, 55, 11), stage=Stage.DONORS
        )
        await session.flush()

        assert (lost.state, lost.units) == (USAGE_ESTIMATED, 2_800)
        assert (paid.state, paid.units) == (USAGE_FACT, 55)

    async def test_the_advertisers_dr_journal_too(self, session: AsyncSession) -> None:
        spent = UsageCollector()
        spent("batch_metrics", UnitsCost.lost_call(50))
        spent("batch_metrics", UnitsCost(20, 20, 2))

        big_sites.journal(session, spent)
        await session.flush()

        assert await _estimates(session) == [("batch_metrics", 50, Stage.ADVERTISERS)]

    async def test_a_lost_answer_reaches_the_journal_end_to_end(
        self, session: AsyncSession
    ) -> None:
        spent = UsageCollector()
        client, _ = _client(httpx.ReadTimeout, None)
        client.on_usage = spent

        with pytest.raises(AhrefsError):
            await client.metrics_by_country("example.com", "2026-11-01")
        runs = RunRepository(session)
        for operation, cost in spent.drain():
            await runs.record_usage(run_id=None, operation=operation, cost=cost, stage=Stage.DONORS)
        await session.flush()

        assert await _estimates(session) == [("by_country", 55, Stage.DONORS)]
