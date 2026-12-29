"""Письма первыми — порядком в очереди (`sales/plan_letters.py`): проход конвейера «Плана работ» сам
ставит сборку, нужную автосборке, и заводит прогон за ней, а не ждёт.

Проверяется то, ради чего правка: сборка встаёт раньше прогона одним проходом — и в паузу между
прогонами; до замков плана, потому что её постановка коммитит; повтор сборки, которая не дала
писем, остаётся автосборке; исход упавшей сборки не теряется. Решение «нужна ли сборка» — подделка
(`autobuild.plan`: его правила — `test_sales_autobuild.py`), постановка, журнал и очередь с правилами
rq — настоящие. Гипотезы и ключи выдуманы.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import pytest
from backend.config import sales as sales_cfg
from backend.config import sales_plan as plan_cfg
from backend.features.sales import autobuild, autobuild_alarm, plan_tick, queue_start
from backend.features.sales.autobuild import Plan
from backend.features.sales.plan_gates import QUEUE_SILENT
from backend.features.sales.plan_models import PlanStatus, SalesPlanModel
from backend.features.sales.plan_moves import NOTHING, Did
from backend.features.sales.queue_jobs import QUEUE_JOB
from backend.features.sales.queue_start import build_job_id
from backend.features.sales.segment_jobs import SEGMENT_JOB
from rq.job import JobStatus
from sqlalchemy.ext.asyncio import AsyncSession
from tests.test_sales_autobuild import _AutoJobs, _second, _Silent
from tests.test_sales_plan_at_once import run_going, watching
from tests.test_sales_plan_tick import (
    LATER,
    collecting,
    conveyor,
    first_wave,
    journal,
    runs_of,
    step,
)
from tests.test_sales_plan_waves import NOW, make_run
from tests.test_sales_segment_estimate import _settings

__all__ = ["_settings", "conveyor"]  # оснастка — та же, что у тестов прохода

SHORT = 17


@pytest.fixture
def jobs() -> _AutoJobs:
    return _AutoJobs()


@pytest.fixture(autouse=True)
def building(monkeypatch: pytest.MonkeyPatch) -> None:
    """Автосборка включена; память её тревоги и сказанного — своя у теста."""
    monkeypatch.setattr(sales_cfg, "AUTOBUILD", True)
    monkeypatch.setattr(sales_cfg, "AUTOSEND", False)
    monkeypatch.setattr(autobuild_alarm, "WATCH", autobuild_alarm.Watch())
    monkeypatch.setattr(autobuild, "SAID", autobuild.Said())


def wants(monkeypatch: pytest.MonkeyPatch, hypothesis_id: int | None) -> list[datetime]:
    """Решение автосборки: не хватает `SHORT` писем и собрать эту гипотезу — или некого. Сборка
    поставлена или идёт — второй не нужно, как у настоящего решения."""
    asked: list[datetime] = []

    async def plan(_session: AsyncSession, jobs: _AutoJobs, *, now: datetime) -> Plan:
        asked.append(now)
        base = Plan(need=20, have=20 - SHORT, day=now.date())
        if hypothesis_id is None:
            return Plan(need=20, have=3, why=autobuild.NO_CANDIDATES, day=now.date())
        job = jobs.fetch_job(build_job_id(hypothesis_id))
        if job is not None and job.get_status() in queue_start.RUNNING:
            return Plan(need=20, have=3, why="идёт сборка", day=now.date())
        return Plan(base.need, base.have, hypothesis_id, "Выдуманная гипотеза", day=base.day)

    monkeypatch.setattr(autobuild, "plan", plan)
    return asked


def put(jobs: _AutoJobs) -> list[str]:
    """Что поставлено в очередь — по порядку."""
    return [str(args[0]) for args, _ in jobs.enqueued]


async def test_the_needed_build_is_put_before_the_run_in_the_same_pass(
    session: AsyncSession, jobs: _AutoJobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Мутанты «прогон ждёт сборку» и «сборка после прогона»: один проход ставит обе задачи, сборку —
    первой: воркер один — письма он возьмёт раньше сбора. Сборка — та же, что у автосборки: с
    пределом недостачи и записью журнала без автора."""
    row = await collecting(session)
    wants(monkeypatch, row.hypothesis_id)

    turn = await step(session, jobs)

    [run] = await runs_of(session, row)
    assert (turn.did, turn.run_id) == (Did.LAUNCHED, run.id)
    assert put(jobs) == [QUEUE_JOB, SEGMENT_JOB]
    assert jobs.enqueued[0][0] == (QUEUE_JOB, row.hypothesis_id, SHORT)
    build, started = await journal(session)
    assert build.target == f"job:{build_job_id(row.hypothesis_id)}"
    assert (build.user_id, build.details["действие"]) == (None, autobuild.AUTO)
    assert started.target != build.target


async def test_nobody_to_build_the_run_goes_alone(
    session: AsyncSession, jobs: _AutoJobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Писем не хватает, а собрать некого — недостачу и закрывает сбор."""
    await collecting(session)
    asked = wants(monkeypatch, None)

    turn = await step(session, jobs)

    assert (turn.did, put(jobs), asked) == (Did.LAUNCHED, [SEGMENT_JOB], [LATER])


async def test_the_build_does_not_wait_for_the_pause_between_the_runs(
    session: AsyncSession, jobs: _AutoJobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Прогон только что кончился: следующий ждёт паузу, а письма его лидам ждать нечего."""
    row = await collecting(session)
    await make_run(session, row, first_wave())
    wants(monkeypatch, row.hypothesis_id)

    turn = await step(session, jobs, now=NOW + timedelta(minutes=1))

    assert turn.did is Did.WAITED
    assert (turn.why or "").startswith("пауза между прогонами плана")
    assert put(jobs) == [QUEUE_JOB]


@pytest.mark.parametrize(
    ("report", "again"),
    [
        ({"prepared": 3, "refreshed": 0, "waiting": {}, "stopped": None}, True),
        ({"prepared": 1, "refreshed": 0, "waiting": {}, "stopped": None}, True),
        ({"prepared": 0, "refreshed": 2, "waiting": {}, "stopped": None}, False),
        ({"prepared": 0, "refreshed": 0, "waiting": {"нет имени": 1}, "stopped": None}, False),
        ({"error": "сбой сборки", "permanent": True}, False),
        (None, False),
    ],
    ids=["wrote", "one-new-letter", "only-rebuilt", "empty", "refused", "crashed"],
)
async def test_a_build_without_new_letters_is_left_to_the_autobuild_pass(
    session: AsyncSession,
    jobs: _AutoJobs,
    monkeypatch: pytest.MonkeyPatch,
    report: dict[str, Any] | None,
    again: bool,
) -> None:
    """Мутант «сборку повторяет каждый проход»: конвейер ходит чаще автосборки, и сборка, которая
    писем не даёт, тратила бы модель на те же лиды. Прогон идёт и тогда."""
    row = await collecting(session)
    job = jobs.known[queue_start.start(jobs, row.hypothesis_id, 5, auto=True).id]
    if report is None:
        job.status = JobStatus.FAILED
    else:
        job.finish(report)
    jobs.enqueued.clear()
    wants(monkeypatch, row.hypothesis_id)

    turn = await step(session, jobs)

    assert turn.did is Did.LAUNCHED
    assert put(jobs) == ([QUEUE_JOB, SEGMENT_JOB] if again else [SEGMENT_JOB])


async def test_partial_stop_waits(
    session: AsyncSession, jobs: _AutoJobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """После первого письма сборку остановил потолок модели. После сброса потолка
    сбор лидов продолжается, а письма ждут очередного прохода автосборки."""
    row = await collecting(session)
    job = jobs.known[queue_start.start(jobs, row.hypothesis_id, 5, auto=True).id]
    job.finish({"prepared": 1, "refreshed": 0, "waiting": {}, "stopped": "потолок модели продаж"})
    jobs.enqueued.clear()
    # После сброса потолка автосборке снова нужна та же гипотеза.
    wants(monkeypatch, row.hypothesis_id)

    turn = await step(session, jobs)

    assert turn.did is Did.LAUNCHED
    assert put(jobs) == [SEGMENT_JOB]

    await autobuild.step(session, jobs, now=LATER + timedelta(minutes=10))
    assert put(jobs) == [SEGMENT_JOB, QUEUE_JOB]
    assert jobs.enqueued[-1][0] == (QUEUE_JOB, row.hypothesis_id, SHORT)


async def test_candidate_changed(
    session: AsyncSession, jobs: _AutoJobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Конвейер проверил А, а повторный выбор дал Б с упавшей сборкой.
    Сбор лидов идёт дальше, повтор Б остаётся штатному проходу автосборки."""
    row = await collecting(session)
    other = await _second(session)
    failed = jobs.known[queue_start.start(jobs, other, 5, auto=True).id]
    failed.status = JobStatus.FAILED
    jobs.enqueued.clear()
    chosen: list[int] = []

    async def plan(_session: AsyncSession, _jobs: _AutoJobs, *, now: datetime) -> Plan:
        candidate = other if chosen else row.hypothesis_id
        chosen.append(candidate)
        return Plan(20, 3, candidate, "Выдуманная гипотеза", day=now.date())

    monkeypatch.setattr(autobuild, "plan", plan)
    turn = await step(session, jobs)

    assert chosen == [row.hypothesis_id, other]
    assert turn.did is Did.LAUNCHED
    assert put(jobs) == [SEGMENT_JOB]
    assert jobs.known[build_job_id(other)] is failed
    assert failed.get_status() is JobStatus.FAILED

    later = LATER + timedelta(seconds=sales_cfg.AUTOBUILD_PASS_SEC)
    await autobuild.step(session, jobs, now=later)
    assert put(jobs) == [SEGMENT_JOB, QUEUE_JOB]
    assert jobs.enqueued[-1][0] == (QUEUE_JOB, other, SHORT)


async def test_the_outcome_of_the_crashed_build_is_kept_before_the_next_one_is_put(
    session: AsyncSession, jobs: _AutoJobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Мутант «постановка мимо памяти автосборки»: сборка одной гипотезы упала, конвейер ставит
    сборку другой — без запоминания исхода тревога «поток писем встал» о падении не узнала бы."""
    row = await collecting(session)
    other = await _second(session)
    wants(monkeypatch, other)
    await autobuild.run(session, jobs, now=NOW)
    jobs.known[build_job_id(other)].status = JobStatus.FAILED
    wants(monkeypatch, row.hypothesis_id)

    await step(session, jobs)

    assert build_job_id(row.hypothesis_id) in jobs.known
    assert autobuild_alarm.WATCH.failed == autobuild_alarm.FAILED.format(name="Выдуманная гипотеза")


async def test_the_build_is_put_before_the_plan_rows_are_locked(
    session: AsyncSession, jobs: _AutoJobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Постановка сборки коммитит сессию: под замком плана она отпустила бы его посреди хода, и
    «Остановить» человека успела бы между проверкой и прогоном."""
    row = await collecting(session)
    wants(monkeypatch, row.hypothesis_id)
    seen: list[str] = []
    locked, build = plan_tick._locked, autobuild.step

    async def lock(*args: Any) -> Any:
        seen.append("замок")
        return await locked(*args)

    async def put_build(*args: Any, **kwargs: Any) -> Plan:
        seen.append("сборка")
        return await build(*args, **kwargs)

    monkeypatch.setattr(plan_tick, "_locked", lock)
    monkeypatch.setattr(autobuild, "step", put_build)

    await step(session, jobs)

    assert seen[0] == "сборка"
    assert seen.count("сборка") == 1
    assert "замок" in seen


async def test_a_silent_queue_puts_nothing_and_holds_the_run(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    row = await collecting(session)

    async def plan(_session: AsyncSession, _jobs: object, *, now: datetime) -> Plan:
        return Plan(20, 3, row.hypothesis_id, "Выдуманная гипотеза", day=now.date())

    monkeypatch.setattr(autobuild, "plan", plan)

    turn = await step(session, _Silent())

    assert (turn.did, turn.why, await runs_of(session, row)) == (Did.WAITED, QUEUE_SILENT, [])


@pytest.mark.parametrize("case", ["switched-off", "no-place", "plan-paused"])
async def test_the_conveyor_does_not_ask_for_a_build_when_it_puts_no_run(
    session: AsyncSession, jobs: _AutoJobs, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """Автосборка выключена, места прогону нет или план на паузе — решение сборки не спрашивается:
    очередь тогда держит сама автосборка, своим проходом."""
    row = await collecting(session)
    asked = wants(monkeypatch, row.hypothesis_id)
    if case == "switched-off":
        monkeypatch.setattr(sales_cfg, "AUTOBUILD", False)
    if case == "no-place":
        monkeypatch.setattr(plan_cfg, "RUNS_AT_ONCE", 1)
        monkeypatch.setattr(plan_tick, "watch", watching())
        await run_going(session, row)
    if case == "plan-paused":
        plan = await session.get_one(SalesPlanModel, row.plan_id)
        plan.status = PlanStatus.PAUSED.value
        await session.flush()

    turn = await step(session, jobs)

    assert (asked, QUEUE_JOB in put(jobs)) == ([], False)
    expected = {"switched-off": Did.LAUNCHED, "no-place": Did.GOING, "plan-paused": NOTHING.did}
    assert turn.did is expected[case]
