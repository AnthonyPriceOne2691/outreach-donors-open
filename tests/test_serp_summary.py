"""Исходы поиска на синтетических ответах DataForSEO без обращения к сети."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from typing import Any

import pytest
from backend.features.ahrefs.units import estimate_run
from backend.features.runs.planning import Candidates, RunPlan, gather_candidates
from backend.features.runs.report import RunReport, run_stats
from backend.features.serp.dataforseo_answers import (
    TASK_OK,
    SerpError,
    Ticker,
    live_items,
    organic_results,
    report_refused,
)
from backend.features.serp.protocol import SerpAnswer, SerpResult, SerpWatch

URL = "https://example.com/article"
GOOD = {"type": "organic", "url": URL, "rank_absolute": 3, "title": "Article"}
BAD = {"type": "organic", "url": URL, "rank_absolute": "broken"}


class SyntheticSearch:
    name = "synthetic"
    spent = 0.0

    def __init__(self, tasks: dict[str, dict[str, Any]]) -> None:
        self.tasks = tasks
        self.answer: SerpAnswer = {}

    async def search(
        self,
        keywords: Sequence[str],
        country: str,
        **kwargs: Any,
    ) -> SerpAnswer:
        self.spent += 0.25
        for key in keywords:
            if key == "late":
                continue
            if key == "posted":
                ticker = Ticker(SerpWatch(), len(keywords))
                await report_refused({key: "rejected"}, {}, ticker, none_taken=False)
                assert ticker.done == 1
                continue
            items, _ = live_items({"tasks": [self.tasks[key]]}, key)
            await asyncio.sleep(0)
            self.answer[key] = organic_results(items, 10, skipped=10)
        return self.answer


def ready(items: object) -> dict[str, Any]:
    return {"status_code": TASK_OK, "result": [{"items": items}]}


@pytest.mark.asyncio
async def test_three_outcomes_and_good_position_survive_resume() -> None:
    source = SyntheticSearch(
        {
            "empty": ready([]),
            "refused": {"status_code": 40501},
            "mixed": ready([BAD, {"type": "paid"}, GOOD]),
        }
    )
    found = await gather_candidates(source, ["empty", "refused", "mixed", "late"], "us")
    assert source.answer["mixed"] == [SerpResult(position=13, url=URL, title="Article")]
    assert found.empty_keywords == ["empty"]
    assert found.refused_keywords == ["refused"]
    assert found.lost_keywords == ["late"]
    assert found.hosts == ["example.com"]
    assert found.texts["example.com"].url == URL
    assert found.found_by == {"example.com": ["mixed"]}
    assert (found.results, found.dropped, found.duplicates) == (1, 0, 0)
    expected = {"empty": 1, "refused": 1, "unparsed": 1}
    assert found.serp_summary == expected
    assert found.cost_usd == 0.25
    restored = Candidates.restored(found.as_dict())
    assert restored.cost_usd == 0.0
    assert restored.serp_summary == expected
    assert restored.texts == found.texts
    plan = RunPlan(restored, [], restored.hosts, estimate_run(1, country_share=0.5))
    stats = run_stats(RunReport(plan=plan), None)
    assert stats["serp_summary"] == expected
    assert stats["keywords_without_results"] == ["empty"]
    assert stats["keywords_lost"] == ["late"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "task",
    [
        ready([BAD]),
        ready([{**GOOD, "rank_absolute": True}]),
        ready([{**GOOD, "rank_absolute": 0}]),
        ready([{**GOOD, "url": " "}]),
        ready([None]),
        ready("wrong structure"),
        {"status_code": TASK_OK, "result": [42]},
        {"result": []},
    ],
)
async def test_unreadable_is_not_empty(task: dict[str, Any]) -> None:
    found = await gather_candidates(SyntheticSearch({"key": task}), ["key"], "us")
    assert found.serp_summary == {"empty": 0, "refused": 0, "unparsed": 1}
    assert found.hosts == []
    assert found.lost_keywords == []


@pytest.mark.asyncio
async def test_hidden_redirect_and_bad_rank(caplog: pytest.LogCaptureFixture) -> None:
    hidden = {**GOOD, "url": "https://www.google.com/goto?url=opaque"}
    source = SyntheticSearch({"hidden": ready([hidden]), "broken": ready([BAD])})
    found = await gather_candidates(source, ["hidden", "broken"], "us")
    assert found.empty_keywords == ["hidden"]
    assert found.serp_summary == {"empty": 1, "refused": 0, "unparsed": 1}
    assert found.hosts == []
    assert found.lost_keywords == []
    assert found.results == 0
    assert any("редирект Google без адреса сайта" in message for message in caplog.messages)


@pytest.mark.asyncio
async def test_partial_post_refusal_is_answered_and_not_late() -> None:
    source = SyntheticSearch({"empty": ready(None)})
    found = await gather_candidates(source, ["posted", "empty", "late"], "us")
    assert found.keywords == 2
    assert found.serp_summary == {"empty": 1, "refused": 1, "unparsed": 0}
    assert found.refused_keywords == ["posted"]
    assert found.lost_keywords == ["late"]


@pytest.mark.asyncio
async def test_parallel_searches_do_not_share_refusals() -> None:
    rejected, empty = await asyncio.gather(
        gather_candidates(SyntheticSearch({"same": {"status_code": 40501}}), ["same"], "us"),
        gather_candidates(SyntheticSearch({"same": ready([])}), ["same"], "us"),
    )
    assert rejected.serp_summary == {"empty": 0, "refused": 1, "unparsed": 0}
    assert empty.serp_summary == {"empty": 1, "refused": 0, "unparsed": 0}


@pytest.mark.asyncio
async def test_complete_rejection_still_raises() -> None:
    ticker = Ticker(SerpWatch(), 1)
    with pytest.raises(SerpError, match="отклонил все задачи"):
        await report_refused({"a": "rejected"}, {}, ticker, none_taken=True)
    assert ticker.done == 1


def test_legacy_candidates_remain_readable() -> None:
    payload = {"hosts": [], "keywords": 1, "results": 0, "empty_keywords": ["a"]}
    old = Candidates.restored(payload)
    assert old.serp_summary == {"empty": 1, "refused": 0, "unparsed": 0}
