"""Границы поиска и сохранения отчёта на синтетических ответах без сети."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from concurrent.futures import ProcessPoolExecutor
from multiprocessing import get_context
from typing import Any

import httpx
import pytest
from backend.features.core.domain import CrawlOutcome, StopReason
from backend.features.crawl.report import CrawlReport
from backend.features.runs.planning import Candidates, SerpText, gather_candidates
from backend.features.serp.dataforseo_answers import (
    TASK_OK,
    SerpError,
    Ticker,
    organic_results,
    report_refused,
    sort_posted,
)
from backend.features.serp.modes import SerpMode
from backend.features.serp.protocol import (
    SerpProgress,
    SerpRows,
    SerpWatch,
    record_refusal,
    refusal_scope,
)
from tests import test_serp_dataforseo as dfs
from tests.test_serp_summary import GOOD, URL, SyntheticSearch, ready


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "broken",
    [ready("wrong items"), {"status_code": TASK_OK, "result": "wrong result"}],
    ids=["items", "result"],
)
async def test_string_in_one_answer_preserves_the_batch(broken: dict[str, Any]) -> None:
    """Поломка — строка вместо списка теряет соседний ответ или выглядит пустой выдачей."""
    source = SyntheticSearch({"bad": broken, "good": ready([GOOD]), "empty": ready([])})
    found = await gather_candidates(source, ["bad", "good", "empty"], "us")

    assert found.keywords == 3
    assert found.hosts == ["example.com"]
    assert found.found_by == {"example.com": ["good"]}
    assert found.empty_keywords == ["empty"]
    assert found.lost_keywords == []
    assert found.serp_summary == {"empty": 1, "refused": 0, "unparsed": 1}


def test_string_is_one_unreadable_list() -> None:
    """Поломка — каждый символ ошибочного списка увеличивает число сбоев разбора."""
    rows = organic_results("wrong items", 10)
    assert isinstance(rows, SerpRows)
    assert rows == []
    assert rows.unparsed == 1


@pytest.mark.parametrize("data", ["wrong", ["wrong"]], ids=["string", "list"])
def test_bad_posted_data_preserves_neighbouring_tasks(data: object) -> None:
    """Поломка — вызов get у чужого типа обрывает разбор оплаченной пачки."""
    tasks = [
        dfs._task("one", "first"),
        {**dfs._task("bad", "broken"), "data": data},
        dfs._task("two", "second"),
    ]
    created, refused, costs = sort_posted(tasks)

    assert created == {"first": "one", "second": "two"}
    assert set(refused) == {""}
    assert "не разобрана" in refused[""]
    assert costs == {"first": dfs.TASK_COST, "second": dfs.TASK_COST}


def test_boolean_prices_are_absent_from_task_costs() -> None:
    """Поломка — True и False превращаются в объявленные цены 1 и 0 долларов."""
    tasks = [
        {**dfs._task("one", "a"), "cost": True},
        {**dfs._task("two", "b"), "cost": False},
        {**dfs._task("three", "c"), "cost": 0},
        dfs._task("four", "d"),
    ]
    created, refused, costs = sort_posted(tasks)

    assert created == {"a": "one", "b": "two", "c": "three", "d": "four"}
    assert refused == {}
    assert costs == {"c": 0.0, "d": dfs.TASK_COST}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "total", "expected"),
    [
        pytest.param(SerpMode.LIVE, True, 0.0, id="live"),
        pytest.param(SerpMode.STANDARD, True, 0.0, id="resumed"),
        pytest.param(SerpMode.STANDARD, 0.25, 0.25, id="numeric-total"),
    ],
)
async def test_boolean_price_cannot_charge_the_adapter(
    mode: SerpMode, total: bool | float, expected: float
) -> None:
    """Поломка — логическая цена попадает в spent или вытесняет числовую цену ответа."""

    def answer(request: httpx.Request) -> httpx.Response:
        assert request.method == ("POST" if mode is SerpMode.LIVE else "GET")
        body = dfs._result([dfs._organic(1, URL)])
        body["cost"] = total
        body["tasks"][0]["cost"] = True
        return httpx.Response(200, json=body)

    watch = SerpWatch(tasks={"key": "old"}) if mode is SerpMode.STANDARD else SerpWatch()
    provider = dfs._provider(answer, mode=mode)
    found = await gather_candidates(provider, ["key"], "us", watch=watch)

    assert found.hosts == ["example.com"]
    assert found.cost_usd == expected
    assert provider.spent == expected


@pytest.mark.asyncio
async def test_nested_failure_restores_the_outer_refusals() -> None:
    """Поломка — исключение смешивает отказы двух покупок или теряет следующий отказ."""
    with refusal_scope() as outer:
        record_refusal(" Before ")
        ticker = Ticker(SerpWatch(), 1)
        with pytest.raises(SerpError, match="отклонил все задачи"), refusal_scope() as inner:
            await report_refused({" Inner  Key ": "rejected"}, {}, ticker, none_taken=True)
        record_refusal("AFTER")
    record_refusal("outside")

    assert ticker.done == 1
    assert inner == {"inner key"}
    assert outer == {"before", "after"}


@pytest.mark.asyncio
async def test_failed_listeners_keep_the_paid_task_for_retry() -> None:
    """Поломка — сбой слушателя теряет номер задачи и вызывает вторую покупку."""
    site = dfs.Provider(results={"key": [dfs._organic(1, URL)]})
    posted: list[tuple[dict[str, str], int]] = []
    progress: list[int] = []

    async def broken_posted(tasks: Mapping[str, str]) -> None:
        posted.append((dict(tasks), len(site.gets)))
        if isinstance(tasks, dict):
            tasks.clear()
        raise RuntimeError("сбой записи номера")

    async def broken_progress(event: SerpProgress) -> None:
        progress.append(event.done)
        raise RuntimeError("сбой записи хода")

    watch = SerpWatch(on_posted=broken_posted, on_progress=broken_progress)
    first = await gather_candidates(dfs._provider(site), ["key"], "us", watch=watch)
    assert watch.tasks == {"key": "task-0-key"}
    assert watch.paid == {"task-0-key"}
    second = await gather_candidates(dfs._provider(site), ["key"], "us", watch=watch)

    assert posted == [({"key": "task-0-key"}, 0)]
    assert progress == [0, 1, 0, 1]
    assert site.posts == 1
    assert site.gets == ["task-0-key", "task-0-key"]
    assert first.hosts == second.hosts == ["example.com"]
    assert first.cost_usd == pytest.approx(dfs.TASK_COST)
    assert second.cost_usd == 0.0


@pytest.mark.asyncio
async def test_parallel_runs_share_only_the_provider_counter() -> None:
    """Поломка — пересекающиеся замеры spent приписывают соседнюю покупку обоим прогонам."""
    site = dfs.Provider()

    async def delayed(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0)
        return site(request)

    provider = dfs._provider(delayed)
    await gather_candidates(provider, ["earlier"], "us")
    before = provider.spent
    first, second = await asyncio.gather(
        gather_candidates(provider, ["one"], "us"),
        gather_candidates(provider, ["two", "three"], "us"),
    )

    assert first.empty_keywords == ["one"]
    assert second.empty_keywords == ["two", "three"]
    assert first.cost_usd == pytest.approx(dfs.TASK_COST)
    assert second.cost_usd == pytest.approx(2 * dfs.TASK_COST)
    assert first.cost_usd + second.cost_usd == pytest.approx(provider.spent - before)
    assert provider.spent == pytest.approx(4 * dfs.TASK_COST)
    assert site.posts == 3


def _resume_in_worker(
    site: dfs.Provider,
    watch: SerpWatch,
) -> tuple[Candidates, int, list[str]]:
    async def resume() -> Candidates:
        return await gather_candidates(dfs._provider(site), ["key"], "us", watch=watch)

    return asyncio.run(resume()), site.posts, site.gets


@pytest.mark.asyncio
async def test_second_process_does_not_charge_the_saved_purchase() -> None:
    """Поломка — новый процесс повторно учитывает цену уже оплаченной задачи при опросе."""
    site = dfs.Provider(results={"key": [dfs._organic(1, URL)]})
    watch = SerpWatch()
    first = await gather_candidates(dfs._provider(site), ["key"], "us", watch=watch)
    assert first.cost_usd == pytest.approx(dfs.TASK_COST)
    assert watch.tasks == {"key": "task-0-key"}
    assert watch.paid == {"task-0-key"}

    with ProcessPoolExecutor(max_workers=1, mp_context=get_context("spawn")) as pool:
        loop = asyncio.get_running_loop()
        resumed, posts, gets = await loop.run_in_executor(pool, _resume_in_worker, site, watch)

    assert posts == 1
    assert gets == ["task-0-key", "task-0-key"]
    assert resumed.hosts == first.hosts == ["example.com"]
    assert resumed.cost_usd == 0.0
    assert Candidates.restored(first.as_dict()).cost_usd == 0.0


@pytest.mark.asyncio
@pytest.mark.parametrize("same_key", [True, False], ids=["one-key", "two-keys"])
async def test_position_one_supplies_the_text_after_position_nine(same_key: bool) -> None:
    """Поломка — первая полученная строка с позиции 9 скрывает текст позиции 1."""
    low = {**dfs._organic(9, "https://blog.example.com/low"), "title": "Low"}
    high = {**dfs._organic(1, URL), "title": "Article", "description": "Best result"}
    tie = {**dfs._organic(1, "https://example.com/tie"), "title": "Tie"}
    results = {"a": [low, high]} if same_key else {"a": [low], "b": [high]}
    results["last"] = [tie]
    site = dfs.Provider(results=results)
    found = await gather_candidates(dfs._provider(site), list(results), "us")

    assert found.hosts == ["example.com"]
    assert found.found_by == {"example.com": list(results)}
    assert (found.results, found.duplicates) == (3, 2)
    assert found.texts == {"example.com": SerpText(URL, "Article", "Best result")}
    assert Candidates.restored(found.as_dict()).texts == found.texts


def test_crawl_failure_snapshot_is_independent() -> None:
    """Поломка — позднее изменение отчёта стирает причины сбоя и счётчики снимка."""
    report = CrawlReport(
        host="example.com",
        outcome=CrawlOutcome.PARTIAL,
        stop_reason=StopReason.UNHEALTHY,
        degradation={"proxy": "timeout"},
        by_level={"proxy": 2},
        health={"errors": 3},
    )
    saved = report.as_dict()
    report.degradation.clear()
    report.by_level["proxy"] = 4
    report.health["errors"] = 5

    assert saved["degradation"] == {"proxy": "timeout"}
    assert saved["by_level"] == {"proxy": 2}
    assert saved["errors"] == 3
    saved["degradation"]["render"] = "offline"
    saved["by_level"].clear()
    assert report.degradation == {}
    assert report.by_level == {"proxy": 4}
    assert report.as_dict()["errors"] == 5


def test_health_cannot_overwrite_the_failure_snapshot() -> None:
    """Поломка — одноимённая метрика заменяет сохранённые причины сбоев числом."""
    report = CrawlReport(
        host="example.com",
        outcome=CrawlOutcome.PARTIAL,
        stop_reason=StopReason.UNHEALTHY,
        degradation={"render": "offline"},
        by_level={"render": 1},
        health={"degradation": 0, "by_level": 0, "errors": 1},
    )
    saved = report.as_dict()
    assert saved["degradation"] == {"render": "offline"}
    assert saved["by_level"] == {"render": 1}
    assert saved["errors"] == 1
