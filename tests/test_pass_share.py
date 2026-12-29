"""Доля дошедших до запроса по странам среди вынесенных вердиктов замера."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from backend.config import judge as judge_cfg
from backend.features.ahrefs.client import AhrefsClient
from backend.features.ahrefs.units import estimate_run
from backend.features.core.domain import DonorStatus, RunStatus
from backend.features.donors.collect import COUNTRIES_FAILED
from backend.features.donors.geo import NO_COUNTRY_DATA
from backend.features.donors.judging import JudgePass, JudgeSummary
from backend.features.donors.repository import DonorRepository
from backend.features.runs import pipeline
from backend.features.runs.pipeline import RunDeps, RunRequest, execute_run
from backend.features.runs.planning import Candidates, RunPlan
from backend.features.runs.report import RunReport, run_stats
from backend.features.runs.repository import RunRepository
from sqlalchemy.ext.asyncio import AsyncSession
from tests.test_run_verdicts import T, _run


def _candidates(hosts: list[str]) -> Candidates:
    return Candidates(hosts=hosts, keywords=1, results=len(hosts), empty_keywords=[], dropped=0)


def _report(count: int) -> RunReport:
    hosts = [f"domain-{i}.example" for i in range(count)]
    plan = RunPlan(_candidates(hosts), fresh=[], new=hosts, estimate=estimate_run(count))
    return RunReport(plan=plan)


async def test_region_rejection_after_judge_cut_counts_as_reached(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Из двух кандидатов один снят судьёй, единственный замер дошёл до стран."""
    monkeypatch.setattr(judge_cfg, "MODE", judge_cfg.JudgeMode.ENFORCE)
    run = await _run(session, "ca")
    hosts = ["cut.example", "far.example"]
    request = RunRequest(
        keywords=run.keywords,
        country=run.country,
        thresholds=T,
        settings_id=run.settings_id,
        run=run,
        candidates=_candidates(hosts),
    )
    donors = AsyncMock(spec=DonorRepository)
    donors.fresh_hosts.return_value = set()
    donors.paid_metrics.return_value = {}
    exclusions = AsyncMock()
    exclusions.excluded_hosts.return_value = {}
    client = MagicMock(spec=AhrefsClient)
    client.on_usage = None
    row = {
        "url": hosts[1],
        "domain_rating": 45,
        "org_traffic": 2000,
        "refdomains": 500,
        "org_keywords": 1000,
    }
    client.batch_metrics.return_value = SimpleNamespace(rows=[row])
    client.metrics_by_country.return_value = SimpleNamespace(
        rows=[{"country": "de", "org_traffic": 1800}]
    )
    deps = RunDeps(MagicMock(), client, donors, RunRepository(session), exclusions)
    summary = JudgeSummary(judged=2, would_cut=1, would_cut_paid=1)
    judged = JudgePass(verdicts={}, summary=summary, rejected={hosts[0]})
    budget = SimpleNamespace(units=100_000, shortage=None)
    with (
        patch.object(pipeline, "budget_of", return_value=budget),
        patch.object(pipeline, "judge_stage", return_value=judged),
        patch.object(pipeline, "hand_over", new_callable=AsyncMock),
    ):
        report = await execute_run(deps, request)

    assert report.plan.new == hosts
    assert client.batch_metrics.await_args_list[0].args[0] == [hosts[1]]
    client.metrics_by_country.assert_awaited_once()
    assert report.by_status == {DonorStatus.UNSUITABLE: 1}
    assert report.reject_reasons == {"CA": 1}
    assert report.actual_pass_share == 1.0
    await session.refresh(run)
    assert run.status is RunStatus.DONE
    assert run.stats is not None
    assert run.stats["actual_pass_share"] == 1.0
    assert run.stats["checked_now"] == 2


@pytest.mark.parametrize("reason", ["Ahrefs не знает домен", "Ahrefs не вернул метрики"])
def test_missing_metrics_do_not_count_as_reached(reason: str) -> None:
    report = _report(1)
    report.record(DonorStatus.UNCHECKED, reason)
    assert report.actual_pass_share == 0.0
    assert run_stats(report, None)["actual_pass_share"] == 0.0


@pytest.mark.parametrize("count", [0, 2])
def test_without_verdicts_share_is_zero(count: int) -> None:
    report = _report(count)
    assert report.actual_pass_share == 0.0
    assert run_stats(report, None)["actual_pass_share"] == 0.0


def test_pending_domain_does_not_dilute_share() -> None:
    report = _report(2)
    report.record(DonorStatus.SUITABLE, "US на 1-м месте по трафику (70%)")
    assert report.actual_pass_share == 1.0
    assert run_stats(report, None)["actual_pass_share"] == 1.0
    report.record(DonorStatus.UNSUITABLE, "DR 5 ниже 20")
    assert report.actual_pass_share == 0.5


@pytest.mark.parametrize("reason", [COUNTRIES_FAILED, NO_COUNTRY_DATA])
def test_country_request_counts_even_without_country_data(reason: str) -> None:
    report = _report(2)
    report.record(DonorStatus.UNCHECKED, reason)
    report.record(DonorStatus.UNCHECKED, "Ahrefs не знает домен")
    assert report.actual_pass_share == 0.5
    assert run_stats(report, None)["actual_pass_share"] == 0.5
