"""Расписание добивок на синтетических сроках и границы разделения модулей."""

from __future__ import annotations

from datetime import UTC, datetime, time, timedelta
from importlib import import_module
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from backend.config import outreach as cfg
from backend.features.core.window import Pace, SendWindow
from backend.features.letters import forecast
from backend.features.letters.forecast_plan import Chains, Clock
from scripts.complexity import measure_file

NOW = datetime(2026, 10, 21, 10, tzinfo=UTC)
HOUR = timedelta(hours=1)
DAY = timedelta(days=1)


def test_schedule_module_and_complexity() -> None:
    schedule = import_module("backend.features.letters.forecast_schedule")
    assert forecast._schedule is schedule._schedule
    assert forecast._BoxPlan is schedule._BoxPlan
    assert forecast._StageChains is schedule._StageChains
    assert schedule._schedule.__module__ == schedule.__name__
    assert schedule._BoxPlan.take.__module__ == schedule.__name__
    source = Path(forecast.__file__)
    assert measure_file(source).lines <= 420
    for path in (source, source.with_name("forecast_schedule.py")):
        metrics = measure_file(path)
        assert metrics.complexity <= 8, (path, metrics.worst, metrics.complexity)


def test_later_due_date_can_precede_a_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ровно на границе час занят, через секунду следующий срок уже свободен."""
    monkeypatch.setattr(cfg, "FOLLOWUP_PER_SENDER_PER_HOUR", 1)
    later = NOW + timedelta(seconds=1)
    chains = forecast._StageChains(
        due={NOW.date(): {1: 2, 2: 1}},
        clock=Clock(),
        arrivals={1: [(later, 1), (NOW, 1)], 2: [(NOW, 1)]},
        busy={},
        recent={1: [NOW - HOUR]},
    )
    daily, first = forecast._schedule(chains, NOW, 1)
    assert first == {1: later, 2: NOW}
    assert daily.due == {NOW.date(): {1: 2, 2: 1}}
    assert chains.arrivals[1] == [(later, 1), (NOW, 1)]
    assert chains.recent[1] == [NOW - HOUR]
    assert forecast._schedule(chains, NOW, 1) == (daily, first)


def test_window_end_and_daily_room_are_independent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cfg, "FOLLOWUP_PER_SENDER_PER_HOUR", 10)
    frame = SendWindow(frozenset(range(7)), time(9), time(11), timedelta(0))
    clock = Clock(frame, ZoneInfo("UTC"), Pace(timedelta(minutes=30)))
    tomorrow = NOW + DAY
    chains = forecast._StageChains(
        due={NOW.date(): {1: 3, 2: 2, 3: 1, None: 1}},
        cap=3,
        sent={2: 2},
        clock=clock,
        arrivals={1: [(NOW, 3)], 2: [(NOW, 2)], 3: [(NOW, 1)]},
        busy={3: NOW + HOUR},
        recent={},
    )
    daily, first = forecast._schedule(chains, NOW, 2)
    assert daily.due == {
        NOW.date(): {1: 2, 2: 1, None: 1},
        tomorrow.date(): {1: 1, 2: 1, 3: 1},
    }
    assert first == {1: NOW, 2: NOW, 3: tomorrow.replace(hour=9)}
    assert daily.clock == Clock(frame, ZoneInfo("UTC"))
    assert daily.sent == {2: 2}
    assert daily.cap == 3


def test_hourly_retry_crosses_midnight_with_whole_batch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cfg, "FOLLOWUP_PER_SENDER_PER_HOUR", 2)
    late = NOW.replace(hour=23, minute=45)
    chains = forecast._StageChains(
        due={late.date(): {1: 2}},
        clock=Clock(),
        arrivals={1: [(late, 2)]},
        busy={},
        recent={1: [late - HOUR, late - timedelta(minutes=5)]},
    )
    daily, first = forecast._schedule(chains, late, 2)
    assert first == {1: late + HOUR}
    assert daily.due == {late.date(): {}, (late + DAY).date(): {1: 2}}


def test_daily_totals_and_missing_clock_keep_their_dates(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cfg, "FOLLOWUP_PER_SENDER_PER_HOUR", 10)
    totals = Chains.flat({NOW.date(): 2})
    timeless = forecast._StageChains(
        due={NOW.date(): {1: 2}}, arrivals={1: [(NOW, 2)]}, busy={}, recent={}
    )
    empty = forecast._StageChains(clock=Clock(), arrivals={}, busy={}, recent={})
    for chains in (totals, timeless, empty):
        daily, first = forecast._schedule(chains, NOW, 2)
        assert daily is chains
        assert first == {}
