"""Конвейер «Плана работ» при нескольких прогонах сразу (`SALES_PLAN_RUNS_AT_ONCE`, `plan_tick.py`).

N прогонов плана идут сразу на весь сервис, столько же гипотез одного плана собирают; гипотезе с
незаконченным прогоном второй не ставится — и под замком её строки, когда прогон завёл другой
процесс; брошенный прогон продолжается, только если есть место; планы — сперва с меньшим числом
идущих прогонов; доля потолка модели — с остатком сметы идущих прогонов; кнопка «Продолжить» — тем же
правилом; опечатка в настройке выключает конвейер. При N = 1 всё как было — это держат тесты прохода
(`test_sales_plan_tick.py`). Оснастка — их же: очередь — подделка с правилами rq, смета — настоящая,
ключи и сайты выдуманы (`*.example.test`).
"""

from __future__ import annotations

from collections.abc import Callable, Collection
from datetime import UTC, datetime
from typing import Any

import pytest
from backend.config import llm as llm_cfg
from backend.config import sales_plan as plan_cfg
from backend.config._base import spared
from backend.features.sales import plan_actions, plan_tick
from backend.features.sales.plan_actions import STOPPED_BY_HAND
from backend.features.sales.plan_budget import Problem, problem
from backend.features.sales.plan_gates import reserved_tokens
from backend.features.sales.plan_models import PlanStage, SalesPlanHypothesisModel
from backend.features.sales.plan_moves import NOTHING, Did, Turn
from backend.features.sales.segment_jobs import SEGMENT_JOB
from backend.features.sales.segment_judge import OPERATION as JUDGE
from backend.features.sales.segment_models import SalesSegmentRunModel, Stage
from backend.features.sales.segment_spend import number
from backend.features.sales.segment_watch import LOST, Watch
from sqlalchemy.ext.asyncio import AsyncSession
from tests.conftest import spent_row
from tests.test_sales_clean_api import _Jobs
from tests.test_sales_plan_tick import (
    LATER,
    WORDS,
    collecting,
    conveyor,
    first_wave,
    jobs,
    runs_of,
    step,
)
from tests.test_sales_plan_waves import NOW, make_plan, make_run, sheet
from tests.test_sales_segment_estimate import _settings

__all__ = ["_settings", "conveyor", "jobs"]  # оснастка — та же, что у тестов прохода

Row = SalesPlanHypothesisModel
Run = SalesSegmentRunModel


def at_once(monkeypatch: pytest.MonkeyPatch, runs: int) -> None:
    monkeypatch.setattr(plan_cfg, "RUNS_AT_ONCE", runs)


def watching(dead: Collection[int] = ()) -> Callable[..., Watch]:
    """Очередь о задачах прогонов: из `dead` задачи нет (воркер умер), остальные живы."""

    def seen(run_id: int, stage: str, *, workers: int | None) -> Watch:
        if run_id in dead:
            return Watch(going=False, stalled=LOST, workers=workers)
        return Watch(going=True, workers=workers)

    return seen


async def run_going(session: AsyncSession, row: Row, **columns: Any) -> Run:
    """Незаконченный прогон листа: строка «идёт», `finished_at` пуст."""
    run = await make_run(session, row, first_wave())
    run.stage, run.finished_at = Stage.JUDGE.value, None
    for name, value in columns.items():
        setattr(run, name, value)
    await session.flush()
    return run


# --- чей ход ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("runs", "stages", "busy", "turn"),
    [
        (1, ("collecting", "waiting"), (), 0),
        (1, ("collecting", "waiting"), (0,), None),
        (2, ("collecting", "waiting"), (0,), 1),
        (2, ("collecting", "collecting", "waiting"), (0, 1), None),
        (2, ("collecting", "collecting", "waiting"), (0,), 1),
        (1, ("sending", "sending", "waiting"), (), None),
        (3, ("sending", "sending", "waiting"), (), 2),
        (2, ("sending", "sending", "sending", "waiting"), (), None),
        (2, ("waiting", "waiting"), (), 0),
    ],
    ids=[
        "one-collects",
        "one-busy-nobody",
        "two-next-starts",
        "two-busy-full",
        "free-collecting-first",
        "one-k+2-waits",
        "three-two-sending-ahead",
        "two-three-sending-too-many",
        "in-order",
    ],
)
def test_n_sheets_collect_at_once_and_n_may_send_ahead(
    monkeypatch: pytest.MonkeyPatch,
    runs: int,
    stages: tuple[str, ...],
    busy: tuple[int, ...],
    turn: int | None,
) -> None:
    """Ход — собирающей без идущего прогона; нет такой, а собирают меньше N — первой ждущей, если
    впереди не больше N в письмах. При N = 1 — прежнее «одна вперёд»."""
    at_once(monkeypatch, runs)
    rows = [Row(id=index, stage=stage) for index, stage in enumerate(stages)]

    chosen = plan_tick._next_row(rows, frozenset(busy))

    assert (None if chosen is None else chosen.id) == turn


# --- проход ----------------------------------------------------------------------------------


async def test_n_runs_go_at_once_and_the_next_sheet_waits_for_a_free_place(
    session: AsyncSession, jobs: _Jobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """N = 2: проход заводит по прогону на проход, пока идут два; третий лист ждёт места, а второй
    прогон первому листу не ставится."""
    at_once(monkeypatch, 2)
    monkeypatch.setattr(plan_tick, "watch", watching())
    plan = await make_plan(session)
    rows = [await sheet(session, plan, keys=WORDS) for _ in range(3)]

    first = await step(session, jobs)
    second = await step(session, jobs)
    third = await step(session, jobs)

    [one], [two] = await runs_of(session, rows[0]), await runs_of(session, rows[1])
    assert (first, second) == (Turn(Did.LAUNCHED, run_id=one.id), Turn(Did.LAUNCHED, run_id=two.id))
    assert third == Turn(Did.GOING, run_id=one.id)
    assert [row.stage for row in rows] == ["collecting", "collecting", "waiting"]
    assert await runs_of(session, rows[2]) == []
    assert [args for args, _ in jobs.enqueued] == [(SEGMENT_JOB, one.id), (SEGMENT_JOB, two.id)]


async def test_a_run_another_process_just_put_keeps_the_sheet_from_a_second_one(
    session: AsyncSession, jobs: _Jobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Прогон завёл другой процесс разбора уже после того, как проход прочёл идущие: ход листа
    проверяет прогоны под замком своей строки — и второго не заводит."""
    monkeypatch.setattr(plan_tick, "watch", watching())
    row = await collecting(session)
    run = await run_going(session, row)

    async def nothing_read(_session: AsyncSession) -> list[Run]:
        return []

    monkeypatch.setattr(plan_tick, "_unfinished", nothing_read)

    turn = await step(session, jobs)

    assert turn == NOTHING
    assert ([found.id for found in await runs_of(session, row)], jobs.enqueued) == ([run.id], [])


@pytest.mark.parametrize(("runs", "resumed"), [(1, False), (2, True)], ids=["full", "room"])
async def test_an_abandoned_run_is_resumed_only_when_there_is_room(
    session: AsyncSession,
    jobs: _Jobs,
    monkeypatch: pytest.MonkeyPatch,
    runs: int,
    resumed: bool,
) -> None:
    """Воркер умер посреди прогона одного плана, а прогон другого плана идёт: место есть —
    брошенный продолжается; места нет — ждёт, и прогонов сразу не больше N."""
    at_once(monkeypatch, runs)
    abandoned = await run_going(session, await collecting(session))
    alive = await run_going(session, await collecting(session))
    monkeypatch.setattr(plan_tick, "watch", watching(dead={abandoned.id}))

    turn = await step(session, jobs)

    if resumed:
        assert turn == Turn(Did.RESUMED, run_id=abandoned.id)
        assert [args for args, _ in jobs.enqueued] == [(SEGMENT_JOB, abandoned.id)]
    else:
        assert (turn, jobs.enqueued) == (Turn(Did.GOING, run_id=alive.id), [])


async def test_a_plan_with_fewer_runs_going_gets_the_free_place_first(
    session: AsyncSession, jobs: _Jobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """N = 3: у первого плана лист уже собирает, у второго не собирает никто — свободное место
    достаётся второму, а не следующему листу первого."""
    at_once(monkeypatch, 3)
    monkeypatch.setattr(plan_tick, "watch", watching())
    busy_plan, idle_plan = await make_plan(session), await make_plan(session)
    await run_going(session, await collecting(session, busy_plan))
    next_in_busy = await sheet(session, busy_plan, keys=WORDS)
    idle = await sheet(session, idle_plan, keys=WORDS)

    turn = await step(session, jobs)

    [launched] = await runs_of(session, idle)
    assert turn == Turn(Did.LAUNCHED, run_id=launched.id)
    assert (next_in_busy.stage, await runs_of(session, next_in_busy)) == ("waiting", [])


# --- доля потолка модели ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("taken", "launched"), [(50_000, False), (250_000, True)], ids=["reserve", "spent"]
)
async def test_the_model_share_counts_what_the_going_runs_will_still_take(
    session: AsyncSession,
    jobs: _Jobs,
    monkeypatch: pytest.MonkeyPatch,
    taken: int,
    launched: bool,
) -> None:
    """Потолок модели продаж 1 000 000 токенов в сутки, доля конвейера — половина; судья сегодня
    потратил 200 000. Идущий прогон обещал 250 000: взял 50 000 — ещё возьмёт 200 000, и вместе со
    сметой нового прогона это больше доли — второй прогон ждёт; взял всё — место в доле есть."""
    at_once(monkeypatch, 2)
    monkeypatch.setattr(plan_tick, "watch", watching())
    monkeypatch.setattr(llm_cfg, "SALES_DAILY_TOKEN_CAP", 1_000_000)
    spent_row(session, operation=JUDGE, units=200_000)
    plan = await make_plan(session)
    estimate, report = {"tokens": 250_000}, {"judge": {"tokens": taken}}
    await run_going(session, await collecting(session, plan), estimate=estimate, report=report)
    second = await sheet(session, plan, keys=WORDS)

    turn = await step(session, jobs, datetime.now(UTC))

    if launched:
        assert turn.did is Did.LAUNCHED
        return
    assert turn.did is Did.WAITED
    assert (turn.why or "").startswith(
        f"доля конвейера в дневном потолке модели продаж — {number(500_000)} токенов: судья "
        f"сегодня потратил {number(200_000)}, идущие прогоны плана возьмут ещё ≈ "
        f"{number(200_000)}, смета прогона ≈ "
    )
    assert await runs_of(session, second) == []


@pytest.mark.parametrize(
    ("estimate", "report", "left"),
    [
        ({"tokens": 250_000}, {"judge": {"tokens": 50_000}}, 200_000),
        ({"tokens": 1_200.0}, {"judge": "нет"}, 1_200),
        ({"tokens": 1_000}, {"judge": {"tokens": 5_000}}, 0),
        ({}, {}, 0),
        ({"tokens": "много"}, {}, 0),
        ({"tokens": True}, {}, 0),
    ],
    ids=["reserve", "float-no-judge", "over-estimate", "no-estimate", "words", "bool"],
)
def test_what_a_going_run_will_still_take(
    estimate: dict[str, Any], report: dict[str, Any], left: int
) -> None:
    """Остаток сметы — смета токенов сверх истраченных судьёй прогона; не число — ноль."""
    assert reserved_tokens(Run(estimate=estimate, report=report)) == left


# --- кнопка «Продолжить» ---------------------------------------------------------------------


@pytest.mark.parametrize(("runs", "stage"), [(1, "waiting"), (2, "collecting")])
async def test_continue_starts_the_sheet_at_once_when_a_place_is_free(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, runs: int, stage: str
) -> None:
    """Другой лист плана собирает, и его прогон идёт: при N = 1 продолженный ждёт очереди, при
    N = 2 место есть — собирает сразу."""
    at_once(monkeypatch, runs)
    plan = await make_plan(session)
    first = await sheet(session, plan, keys=WORDS)
    await run_going(session, await collecting(session, plan))
    first.stage, first.started_at = PlanStage.STOPPED.value, NOW
    first.problems = [problem(Problem.STOPPED, STOPPED_BY_HAND, NOW)]
    await session.flush()

    await plan_actions.resume_hypothesis(session, first.id, author_id=None, now=LATER)

    assert first.stage == stage


# --- настройка -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "runs", "unread"),
    [("3", 3, False), ("5", 5, False), ("три", 1, True), ("0", 1, True), ("6", 1, True)],
)
def test_runs_at_once_reads_one_to_five_and_a_typo_switches_the_conveyor_off(
    monkeypatch: pytest.MonkeyPatch, raw: str, runs: int, unread: bool
) -> None:
    """Целое от 1 до 5; иначе — умолчание 1 и непрочитанная настройка, а с ней конвейер выключен
    (`config/sales_plan.ENABLED`), пока её не поправят."""
    monkeypatch.setenv("SALES_PLAN_RUNS_AT_ONCE", raw)

    found, missed = spared(plan_cfg._Plan, plan_cfg._FALLBACKS)

    assert (found.runs_at_once, missed) == (
        runs,
        {"SALES_PLAN_RUNS_AT_ONCE": raw} if unread else {},
    )
