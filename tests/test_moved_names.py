"""Подмены после импорта должны доходить до вынесенных обработчиков."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock

import pytest
from backend.config import outreach as cfg
from backend.features.core import stages
from backend.features.core.domain import Stage
from backend.features.letters import followups, forecast, forecast_schedule
from backend.features.letters.forecast_plan import Chains
from backend.features.letters.transport import NullTransport
from backend.features.ops import limit_mail, mail_caps
from backend.features.outreach import followup_caps
from sqlalchemy import false
from sqlalchemy.ext.asyncio import AsyncSession
from tests.test_followup_own_values import _policy, _sales_box
from tests.test_followups import _chain_start
from tests.test_followups_pace import DUE

NOW = datetime(2026, 12, 29, 10, tzinfo=UTC)


async def test_policy_and_connection_are_read_at_call(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    connected = AsyncMock(return_value=True)
    policy = AsyncMock(return_value=stages.CURRENT)
    monkeypatch.setattr(stages, "sales_connected", connected)
    monkeypatch.setattr(stages, "mail_policy", policy)
    policies, sales, broken = await followups._followup_policies(session)
    connected.assert_awaited_once_with(session)
    policy.assert_any_await(session, Stage.SALES, "Правила добивок")
    assert policies[Stage.SALES] is stages.CURRENT
    assert sales == (Stage.SALES,)
    assert broken is False

    connected.return_value = False
    policies, sales, broken = await followups._followup_policies(session)
    assert Stage.SALES not in policies
    assert sales == ()
    assert broken is False


@pytest.mark.usefixtures("filled_legal")
async def test_forecast_and_send_read_the_same_policy(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cfg, "FOLLOWUP_PER_SENDER_PER_DAY", 5)
    monkeypatch.setattr(cfg, "FOLLOWUP_PER_SENDER_PER_HOUR", 10)
    box, (pending,) = await _sales_box(session, 1)
    assert pending.next_action_at is not None
    assert pending.next_action_at <= DUE
    _policy(monkeypatch, stages.MailPolicy(followup_per_sender_per_day=0, followup_gap_min=0))
    policy = AsyncMock(wraps=stages.mail_policy)
    monkeypatch.setattr(stages, "mail_policy", policy)

    prediction = await forecast.forecast(session, Stage.SALES, days=2, back=0, now=DUE)
    policy.assert_any_await(session, Stage.SALES, forecast.WHAT)
    assert [day.followups for day in prediction.days] == [0, 0]
    assert prediction.followup_at == {}

    policy.reset_mock()
    report = await followups.send_due(session, transport=NullTransport(), limit=1, now=DUE)
    policy.assert_any_await(session, Stage.SALES, "Правила добивок")
    assert (report.sent, report.postponed, dict(report.capped)) == (0, 1, {box: 1})
    await session.refresh(pending)
    assert pending.next_action_at == followup_caps.day_start(DUE) + timedelta(days=1)


async def test_sales_registry_is_read_at_call(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    mail = Mock()
    mail.connected = AsyncMock(return_value=True)
    mail.policy = AsyncMock(return_value=stages.CURRENT)
    registry = stages._Registry()
    monkeypatch.setattr(stages, "_SALES", registry)
    assert not await stages.sales_connected(session)
    stages.register_sales(lambda: mail)
    policies, sales, broken = await followups._followup_policies(session)
    assert policies[Stage.SALES] is stages.CURRENT
    assert sales == (Stage.SALES,)
    assert broken is False
    mail.connected.assert_awaited_once_with(session)
    mail.policy.assert_awaited_once_with(session)


async def test_claim_reads_old_due_name(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    chain = followups.Chain(session, now=NOW)
    due = Mock(return_value=(false(),))
    monkeypatch.setattr(followups, "_due", due)
    assert await chain.claim() is None
    due.assert_called_once_with(NOW)


@pytest.mark.usefixtures("filled_legal")
async def test_claim_warns_through_old_logger(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = "no-anchor.example.test"
    letter, _ = await _chain_start(session, host=host, followup_days=[1, 1])
    letter.internet_message_id = None
    await session.flush()
    logger = Mock()
    monkeypatch.setattr(followups, "logger", logger)
    claimed = await followups.Chain(session, now=DUE).claim()
    assert claimed is not None
    assert claimed.previous_id == letter.id
    assert claimed.step == 1
    assert claimed.anchor is None
    logger.warning.assert_called_once()
    message, logged_host = logger.warning.call_args.args
    assert logged_host == host
    assert "нет своего Message-ID" in message
    assert "добивка уйдёт без заголовков цепочки" in message


async def test_hourly_queries_read_old_names(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    lane = Mock(wraps=followup_caps.in_hourly_lane)
    chained = Mock(return_value=false())
    monkeypatch.setattr(followup_caps, "in_hourly_lane", lane)
    monkeypatch.setattr(followup_caps, "chain_followup", chained)
    assert await followup_caps.this_hour_of(session, -1, NOW) == 0
    assert await followup_caps.hourly_history(session, NOW, {-1}) == {}
    assert lane.call_count == 2
    assert chained.call_count == 2


def test_schedule_reads_old_name(monkeypatch: pytest.MonkeyPatch) -> None:
    chains = Chains()
    expected = (Chains(cap=7), {3: NOW + timedelta(minutes=5)})
    schedule = Mock(return_value=expected)
    monkeypatch.setattr(forecast, "_schedule", schedule)
    result = forecast_schedule.for_stage(chains, NOW, 2, Stage.DONORS, stages.CURRENT)
    schedule.assert_called_once_with(chains, NOW, 2)
    assert result == expected


async def test_limit_reads_policy_and_old_cap_name(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    policy = AsyncMock(return_value=stages.CURRENT)
    monkeypatch.setattr(stages, "mail_policy", policy)
    caps = Mock()
    caps.daily_cap.return_value = 17
    monkeypatch.setattr(limit_mail, "followup_caps", caps)
    daily, source = await mail_caps.followup_daily(session, Stage.DONORS)
    policy.assert_awaited_once_with(session, Stage.DONORS, "Лимит добивок с ящика")
    caps.daily_cap.assert_called_once_with(None)
    assert daily == 17
    assert source == "OUTREACH_FOLLOWUP_PER_SENDER_PER_DAY"


async def test_limit_reads_replaced_stages_module(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bridge = Mock()
    bridge.mail_policy = AsyncMock(side_effect=stages.SalesNotConnectedError("проверка"))
    bridge.SalesNotConnectedError = stages.SalesNotConnectedError
    monkeypatch.setattr(limit_mail, "stages", bridge)
    result = await mail_caps.followup_daily(session, Stage.SALES)
    bridge.mail_policy.assert_awaited_once_with(session, Stage.SALES, "Лимит добивок с ящика")
    assert result == (None, mail_caps.UNAVAILABLE)


async def test_limit_row_reads_old_daily_name(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    daily = AsyncMock(return_value=(13, "проверка"))
    monkeypatch.setattr(limit_mail, "_followup_daily", daily)
    lane = limit_mail._lanes()[0]
    facts = limit_mail._Facts(NOW, [], {}, {}, {}, {})
    row = await limit_mail._followup_row(session, lane, [], facts)
    daily.assert_awaited_once_with(session, lane.stage)
    assert row.per_day == 13
    assert "проверка" in row.source
