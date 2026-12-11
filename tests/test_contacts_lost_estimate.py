"""Потерянный ответ платного поиска адресов — в расход оценкой (слово владельца 30.11.2026).

Поиск, который мог дойти до сервиса, с #717 не повторяется. До 30.11 потерянный ответ считался
отказом: запрос не попадал в оплаченные, и журнал его не видел, хотя кредит мог быть списан.
Теперь он своего типа (`ProviderLostError`): в счёте прохода — оплаченный, в расходе — строкой
оценкой со своим этапом, рядом со строкой оплаченных.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from backend.features.contacts.provider import (
    HunterProvider,
    ProviderError,
    ProviderLostError,
    Quota,
)
from backend.features.contacts.provider_step import ProviderStep
from backend.features.contacts.search import (
    CONTACTS_OPERATION,
    SearchReport,
    _Keeper,
    _record_paid,
)
from backend.features.contacts.step_counters import StepCounters
from backend.features.core.domain import ContactStatus, Stage
from backend.features.core.models.ops import USAGE_ESTIMATED, USAGE_FACT, UsageRecordModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession


def _hunter(trouble: Exception) -> HunterProvider:
    def answer(request: httpx.Request) -> httpx.Response:
        raise trouble

    return HunterProvider(httpx.AsyncClient(transport=httpx.MockTransport(answer)), api_key="k")


class TestTheClient:
    @pytest.mark.parametrize(
        "trouble", [httpx.ReadTimeout("молчит"), httpx.RemoteProtocolError("оборвалось")], ids=str
    )
    async def test_a_search_lost_after_delivery_is_its_own_kind(self, trouble: Exception) -> None:
        with pytest.raises(ProviderLostError, match="запрос мог дойти"):
            await _hunter(trouble).find_emails("site-sample.com")

    async def test_no_connection_is_a_plain_failure(self) -> None:
        with pytest.raises(ProviderError) as caught:
            await _hunter(httpx.ConnectError("нет связи")).find_emails("site-sample.com")

        assert not isinstance(caught.value, ProviderLostError)

    async def test_a_free_read_is_never_lost(self) -> None:
        with pytest.raises(ProviderError) as caught:
            await _hunter(httpx.ReadTimeout("молчит")).account()

        assert not isinstance(caught.value, ProviderLostError)


class _LostSearch:
    name = "hunter"

    async def quota(self) -> Quota:
        raise AssertionError("остаток ступень не спрашивает")

    async def find_emails(self, host: str) -> list[Any]:
        raise ProviderLostError("ответ провайдера не пришёл, запрос мог дойти: молчит")


async def test_the_step_counts_a_lost_search_as_paid() -> None:
    counters = StepCounters()
    step = ProviderStep(_LostSearch(), counters)

    status = await step.run("site-sample.com", SimpleNamespace(route=None, last_try=True))  # type: ignore[arg-type]

    assert status is ContactStatus.ERROR
    assert (counters.provider_entered, counters.provider_refused, counters.provider_lost) == (
        1,
        0,
        1,
    )
    assert counters.paid == 1


async def _journal(session: AsyncSession) -> list[tuple[int | None, str, Stage | None]]:
    session.expire_all()
    rows = await session.scalars(
        select(UsageRecordModel)
        .where(UsageRecordModel.operation == CONTACTS_OPERATION)
        .order_by(UsageRecordModel.id)
    )
    return [(row.units, row.state, row.stage) for row in rows]


class _Saved:
    async def save(self, results: list[Any]) -> int:
        return 0


class TestTheJournal:
    async def test_a_lost_search_is_an_estimate_beside_the_paid(
        self, session: AsyncSession
    ) -> None:
        _record_paid(session, 2, 1, Stage.ADVERTISERS)
        await session.flush()

        assert await _journal(session) == [
            (2, USAGE_FACT, Stage.ADVERTISERS),
            (1, USAGE_ESTIMATED, Stage.ADVERTISERS),
        ]

    async def test_a_neighbour_written_in_flight_is_not_written_twice(
        self, session: AsyncSession
    ) -> None:
        """Запрос соседа, ещё ждущий ответа, журнал пишет «в пути» оплаченным. Потеряется его
        ответ позже — второй строки нет; новый потерянный — строкой оценкой."""
        counters = StepCounters(provider_entered=2)
        keep = _Keeper(
            session,
            _Saved(),  # type: ignore[arg-type]
            SimpleNamespace(counters=counters),  # type: ignore[arg-type]
            Stage.SALES,
            SearchReport(),
        )

        await keep(SimpleNamespace())  # type: ignore[arg-type]
        counters.provider_lost = 1
        await keep(SimpleNamespace())  # type: ignore[arg-type]
        counters.provider_entered, counters.provider_lost = 3, 2
        await keep(SimpleNamespace())  # type: ignore[arg-type]

        assert await _journal(session) == [
            (2, USAGE_FACT, Stage.SALES),
            (1, USAGE_ESTIMATED, Stage.SALES),
        ]
