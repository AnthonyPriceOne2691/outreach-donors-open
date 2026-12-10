"""Отказ потолка модели самому вызову — не сбой: проход и сборка встают словами потолка.

Строгий потолок ядра проверяет потолок при резерве вызова (`post_chat`, 30.11.2026) и отказывает
тем же `LlmCapExceededError`, что ранняя проверка до вызова. Раньше продажи ловили его только у
ранней проверки: в окне судьи отказ сайта считался «судья упал на сайте», и окно брало новые
сайты; у разбора описания и у сборки писем падал проход целиком. Теперь — как у ранней проверки:
окно и разбор останавливают проход словами (`tally.stopped`), сборка — свои слова (`stopped`).
"""

from __future__ import annotations

from typing import Any

import pytest
from backend.config import sales as sales_cfg
from backend.config.judge import JudgeMode
from backend.features.core import usage
from backend.features.letters.rewrite import RewriteResult
from backend.features.sales import queue, segment_window
from backend.features.sales.segment_judge import SegmentClient, SegmentVerdict
from backend.features.sales.segment_judging import judge_run
from backend.features.sales.segment_models import Lane
from backend.features.sales.segment_window import Ask, Judged, Site
from sqlalchemy.ext.asyncio import AsyncSession
from tests import test_sales_send_world as w
from tests.test_sales_queue import _build, _letters
from tests.test_sales_segment_judging import candidates, judge
from tests.test_sales_segment_run import ANSWERS, NEWS, SEGMENT, SHOP, Model, hypothesis, make_run

#: Слова отказа — как их пишет ядро: экран показывает их как есть.
WORDS = "потолок расхода на модель продаж за день достигнут: 120 из 100 токенов"


@pytest.fixture
async def world(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> w.World:
    return await w.world(session, monkeypatch)


async def test_a_refused_call_in_the_window_stops_the_pass_and_takes_no_more_sites(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    # По одному сайту: видно, что после отказа новых не берут.
    monkeypatch.setattr(sales_cfg, "SEGMENT_JUDGE_CONCURRENCY", 1)
    owner = await hypothesis(session)
    run = await make_run(session, owner)
    sites = await candidates(session, run.id, owner.id, SHOP, NEWS)
    asked: list[str] = []

    async def refused(site: Site, _ask: Ask, _known: SegmentVerdict | None) -> Judged:
        asked.append(site.host)
        raise usage.LlmCapExceededError(WORDS)

    monkeypatch.setattr(segment_window, "_one", refused)

    tally = await judge_run(
        session,
        run_id=run.id,
        segment=SEGMENT,
        mode=JudgeMode.ENFORCE,
        client=judge(Model(ANSWERS)),
        home=None,
    )

    assert (tally.stopped, tally.failed) == (WORDS, 0)  # остановка словами, а не «упал на сайте»
    assert len(asked) == 1  # после отказа окно сайтов не берёт
    assert [site.lane for site in sites] == [Lane.PENDING, Lane.PENDING]  # ждут следующего прохода


async def test_a_refused_scope_call_stops_the_pass_before_the_sites(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = await hypothesis(session)
    run = await make_run(session, owner)
    sites = await candidates(session, run.id, owner.id, SHOP, NEWS)
    asked: list[str] = []

    async def refused(_client: SegmentClient, _segment: str) -> Any:
        raise usage.LlmCapExceededError(WORDS)

    async def judged(site: Site, _ask: Ask, _known: SegmentVerdict | None) -> Judged:
        asked.append(site.host)
        raise AssertionError("к сайтам проход не идёт")

    monkeypatch.setattr(SegmentClient, "scope", refused)
    monkeypatch.setattr(segment_window, "_one", judged)

    tally = await judge_run(
        session,
        run_id=run.id,
        segment=SEGMENT,
        mode=JudgeMode.ENFORCE,
        client=judge(Model(ANSWERS)),
        home=None,
    )

    assert (tally.stopped, asked) == (WORDS, [])
    assert [site.lane for site in sites] == [Lane.PENDING, Lane.PENDING]


class RefusedSecond(w.CorridorRewriter):
    """Второй вызов модели отказан строгим потолком — при резерве, а не проверкой до попытки."""

    async def rewrite(self, *args: Any, **kwargs: Any) -> RewriteResult:
        if self.seen:
            raise usage.LlmCapExceededError(WORDS)
        return await super().rewrite(*args, **kwargs)


async def test_a_refused_rewrite_stops_the_build_in_words_and_keeps_what_was_built(
    session: AsyncSession, world: w.World
) -> None:
    for name in ("one", "two", "three"):
        await w.lead(session, world.hypothesis_id, f"{name}@{name}.example.test")

    report: queue.QueueReport = await _build(session, world, RefusedSecond())

    assert (report.prepared, report.stopped, report.tokens_spent) == (1, WORDS, 37)
    assert len(await _letters(session)) == 1  # письмо второго лида не записано — возьмёт следующая
