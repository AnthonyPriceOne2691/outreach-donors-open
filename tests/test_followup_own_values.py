"""Правила добивок этапа на синтетических цепочках со штатной базой и NullTransport."""

from __future__ import annotations

from dataclasses import replace
from datetime import time, timedelta
from zoneinfo import ZoneInfo

import pytest
from backend.config import outreach as cfg
from backend.features.core import stages
from backend.features.core.domain import ReplyKind, Stage
from backend.features.core.models.outreach import (
    CampaignModel,
    MessageModel,
    ReplyModel,
    SenderModel,
)
from backend.features.core.stages import MailPolicy
from backend.features.core.window import SendWindow
from backend.features.letters import followup_pace, forecast
from backend.features.letters.followups import Chain, send_due
from backend.features.letters.forecast_plan import Clock
from backend.features.letters.transport import NullTransport
from backend.features.outreach import followup_caps
from sqlalchemy.ext.asyncio import AsyncSession
from tests.test_followups_pace import DUE, _on_one_box


@pytest.fixture(autouse=True)
def _shared(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cfg, "FOLLOWUP_PER_SENDER_PER_DAY", 5)
    monkeypatch.setattr(cfg, "FOLLOWUP_GAP_MIN", 6)
    monkeypatch.setattr(cfg, "FOLLOWUP_PER_SENDER_PER_HOUR", 10)


def test_defaults_inherit() -> None:
    for name in ("followup_per_sender_per_day", "followup_gap_min"):
        assert getattr(MailPolicy(), name) is None


@pytest.mark.parametrize(
    ("cap", "gap"),
    [(-1, None), (None, -1), (3, 241), (True, 1), (3, False)],
)
def test_policy_validates_boundaries(cap: int | None, gap: int | None) -> None:
    with pytest.raises(ValueError, match="добивок"):
        MailPolicy(followup_per_sender_per_day=cap, followup_gap_min=gap)


@pytest.mark.parametrize(
    ("cap", "gap", "limit", "minutes"),
    [
        (3, 10, 3, 10),
        (None, 10, 5, 10),
        (3, None, 3, 6),
        (None, None, 5, 6),
        (0, None, 0, 6),
        (None, 0, 5, 0),
        (0, 0, 0, 0),
        (3, 240, 3, 240),
    ],
)
def test_independent_rules_and_reset(
    cap: int | None,
    gap: int | None,
    limit: int,
    minutes: int,
) -> None:
    policy = MailPolicy(followup_per_sender_per_day=cap, followup_gap_min=gap)
    rule = followup_pace.Rules.for_policy(policy)
    assert (rule.cap, rule.gaps.pace.gap) == (limit, timedelta(minutes=minutes))
    assert followup_caps.daily_cap(cap) == limit
    clock = forecast._chain_clock(Stage.SALES, Clock(), gap_min=gap)
    if minutes == 0:
        assert clock.pace is None
        assert followup_pace.pace(gap_min=gap) is None
    else:
        assert clock.pace == rule.gaps.pace
    reset = replace(policy, followup_per_sender_per_day=None, followup_gap_min=None)
    inherited = followup_pace.Rules.for_policy(reset)
    assert (inherited.cap, inherited.gaps.pace.gap) == (5, timedelta(minutes=6))


def _policy(monkeypatch: pytest.MonkeyPatch, policy: MailPolicy) -> None:
    """Подставляем только ответ этапа. Проход и прогноз читают его обычным путём."""
    original = stages.mail_policy

    async def connected(session: AsyncSession) -> bool:
        return True

    async def for_stage(session: AsyncSession, stage: Stage, what: str) -> MailPolicy:
        if stage is Stage.SALES:
            return policy
        return await original(session, stage, what)

    monkeypatch.setattr(stages, "sales_connected", connected)
    monkeypatch.setattr(stages, "mail_policy", for_stage)


async def _sales_box(session: AsyncSession, count: int) -> tuple[int, list[MessageModel]]:
    """Готовые строки цепочек одного ящика для проверки до сборки текста добивки."""
    hosts = [f"own-{index}.example.test" for index in range(count)]
    letters = await _on_one_box(session, *hosts)
    box = letters[0].sender_id
    assert box is not None
    sender = await session.get(SenderModel, box)
    assert sender is not None
    sender.stage = Stage.SALES
    for letter in letters:
        campaign = await session.get(CampaignModel, letter.campaign_id)
        assert campaign is not None
        campaign.stage = Stage.SALES
    await session.flush()
    return box, letters


@pytest.mark.usefixtures("filled_legal")
class TestSalesFollowups:
    @pytest.mark.parametrize(
        ("cap", "gap", "limit", "minutes"),
        [(3, 10, 3, 10), (None, 10, 5, 10), (3, None, 3, 6), (None, None, 5, 6)],
    )
    async def test_pass_and_forecast_agree_on_the_first_available_time(
        self,
        session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
        cap: int | None,
        gap: int | None,
        limit: int,
        minutes: int,
    ) -> None:
        box, letters = await _sales_box(session, 6)
        last = letters.pop()
        last.next_action_at = None
        handed = DUE - timedelta(minutes=1)
        last.sent_at = handed
        await session.flush()
        policy = MailPolicy(followup_per_sender_per_day=cap, followup_gap_min=gap)
        _policy(monkeypatch, policy)
        factor = 1 + 0.5 * followup_pace.seeded(box, last.id)
        expected = handed + timedelta(minutes=minutes) * factor

        prediction = await forecast.forecast(session, Stage.SALES, days=2, back=0, now=DUE)
        assert prediction.followup_at == {box: expected}
        assert [day.followups for day in prediction.days] == [limit, 5 - limit]
        report = await send_due(session, transport=NullTransport(), limit=5, now=DUE)
        assert (report.sent, report.resting, report.free_at) == (0, 5, expected)
        for letter in letters:
            await session.refresh(letter)
            assert letter.next_action_at == prediction.followup_at[box]

    async def test_zero_cap_holds_all_without_losing_due_dates(
        self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        box, letters = await _sales_box(session, 2)
        _policy(monkeypatch, MailPolicy(followup_per_sender_per_day=0))
        tomorrow = followup_caps.day_start(DUE) + timedelta(days=1)
        assert await Chain(session, now=DUE).day_wait(box) == tomorrow - DUE
        assert await followup_caps.wait(session, box, DUE, cap=0) == tomorrow - DUE
        prediction = await forecast.forecast(session, Stage.SALES, days=2, back=0, now=DUE)
        assert [day.followups for day in prediction.days] == [0, 0]
        assert prediction.followup_at == {}
        report = await send_due(session, transport=NullTransport(), limit=5, now=DUE)
        assert (report.sent, report.postponed, dict(report.capped)) == (0, 2, {box: 2})
        for letter in letters:
            await session.refresh(letter)
            assert letter.next_action_at == tomorrow

    async def test_cap_uses_today_count_and_reset_restores_shared_room(
        self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        box, letters = await _sales_box(session, 4)
        for prior in letters[:3]:
            prior.step = 1
            prior.sent_at = DUE - timedelta(hours=2)
            prior.next_action_at = None
        await session.flush()
        policy = MailPolicy(followup_per_sender_per_day=3, followup_gap_min=0)
        _policy(monkeypatch, policy)
        tomorrow = followup_caps.day_start(DUE) + timedelta(days=1)
        assert await followup_caps.today_of(session, box, DUE) == 3
        assert (await followup_caps.today_by_box(session, DUE))[box] == 3
        assert await Chain(session, now=DUE).day_wait(box) == tomorrow - DUE
        assert await followup_caps.wait(session, box, DUE, cap=None) is None
        prediction = await forecast.forecast(session, Stage.SALES, days=2, back=0, now=DUE)
        assert [day.followups for day in prediction.days] == [0, 1]
        assert prediction.followup_at == {box: tomorrow}
        reset = replace(policy, followup_per_sender_per_day=None, followup_gap_min=None)
        _policy(monkeypatch, reset)
        assert await Chain(session, now=DUE).day_wait(box) is None
        restored = await forecast.forecast(session, Stage.SALES, days=2, back=0, now=DUE)
        assert [day.followups for day in restored.days] == [1, 0]
        assert restored.followup_at == {box: DUE}
        _policy(monkeypatch, policy)
        report = await send_due(session, transport=NullTransport(), limit=5, now=DUE)
        assert dict(report.capped) == {box: 1}
        await session.refresh(letters[-1])
        assert letters[-1].next_action_at == tomorrow

    async def test_zero_gap_keeps_the_shared_hourly_limit(
        self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        box, (prior, pending) = await _sales_box(session, 2)
        prior.step = 1
        prior.sent_at = DUE - timedelta(minutes=1)
        prior.next_action_at = None
        await session.flush()
        _policy(monkeypatch, MailPolicy(followup_per_sender_per_day=3, followup_gap_min=0))
        monkeypatch.setattr(cfg, "FOLLOWUP_PER_SENDER_PER_HOUR", 1)
        assert await followup_caps.this_hour_of(session, box, DUE) == 1
        prediction = await forecast.forecast(session, Stage.SALES, days=1, back=0, now=DUE)
        expected = DUE + timedelta(hours=1)
        assert prediction.followup_at == {box: expected}
        report = await send_due(session, transport=NullTransport(), limit=5, now=DUE)
        assert (report.sent, report.resting, report.postponed) == (0, 0, 1)
        assert report.capped.total() == 0
        await session.refresh(pending)
        assert pending.next_action_at == expected

    async def test_missing_sender_uses_shared_daily_limit(
        self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        missing = -1
        assert await session.get(SenderModel, missing) is None
        chain = Chain(session, now=DUE)
        assert await chain.day_wait(missing) is None
        monkeypatch.setattr(cfg, "FOLLOWUP_PER_SENDER_PER_DAY", 0)
        tomorrow = followup_caps.day_start(DUE) + timedelta(days=1)
        assert await chain.day_wait(missing) == tomorrow - DUE

    @pytest.mark.parametrize("kind", [ReplyKind.HUMAN, ReplyKind.UNSUBSCRIBE])
    async def test_sales_answer_after_claim_prevents_restore(
        self, session: AsyncSession, kind: ReplyKind
    ) -> None:
        _, (letter,) = await _sales_box(session, 1)
        previous = ReplyModel(
            thread_id=letter.thread_id,
            message_id=letter.id,
            kind=ReplyKind.HUMAN,
            raw_body="Earlier discussion",
        )
        session.add(previous)
        await session.flush()
        chain = Chain(session, now=DUE, extra=(Stage.SALES,))
        claimed = await chain.claim()
        assert claimed is not None
        assert claimed.prior_sales_answers == (previous.id,)
        await chain.restore(claimed, delay=timedelta(hours=1))
        await session.refresh(letter)
        assert letter.next_action_at == DUE + timedelta(hours=1)

        letter.next_action_at = DUE
        await session.flush()
        claimed = await chain.claim()
        assert claimed is not None
        session.add(
            ReplyModel(
                thread_id=letter.thread_id,
                message_id=letter.id,
                kind=kind,
                raw_body="New response",
                from_email="another@example.test",
            )
        )
        await session.flush()
        await chain.restore(claimed, delay=timedelta(hours=1))
        await session.refresh(letter)
        assert letter.next_action_at is None

    async def test_policy_refusal_preserves_sales_and_allows_donors(
        self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _, (sales,) = await _sales_box(session, 1)
        (donor,) = await _on_one_box(session, "available.example.test")
        due = sales.next_action_at
        assert due is not None
        assert due <= DUE
        original = stages.mail_policy
        refused: list[Stage] = []

        async def connected(session: AsyncSession) -> bool:
            return True

        async def policy(session: AsyncSession, stage: Stage, what: str) -> MailPolicy:
            if stage is Stage.SALES:
                refused.append(stage)
                raise stages.SalesNotConnectedError(what, "политика недоступна")
            return await original(session, stage, what)

        monkeypatch.setattr(stages, "sales_connected", connected)
        monkeypatch.setattr(stages, "mail_policy", policy)
        report = await send_due(session, transport=NullTransport(), limit=5, now=DUE)
        assert refused == [Stage.SALES]
        assert (report.sent, report.waiting, report.postponed) == (1, 1, 0)
        await session.refresh(sales)
        await session.refresh(donor)
        assert sales.next_action_at == due
        assert donor.next_action_at is None

    async def test_hourly_history_expires_after_the_inclusive_boundary(
        self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        box, (prior, pending) = await _sales_box(session, 2)
        prior.step = 1
        prior.next_action_at = None
        prior.sent_at = DUE - timedelta(minutes=30)
        boundary = DUE + timedelta(minutes=30)
        pending.next_action_at = boundary
        await session.flush()
        _policy(monkeypatch, MailPolicy(followup_gap_min=0))
        monkeypatch.setattr(cfg, "FOLLOWUP_PER_SENDER_PER_HOUR", 1)
        assert await followup_caps.this_hour_of(session, box, boundary) == 1
        first = await forecast.forecast(session, Stage.SALES, days=1, back=0, now=DUE)
        assert first.followup_at == {box: boundary + timedelta(hours=1)}
        assert [day.followups for day in first.days] == [1]
        later = boundary + timedelta(seconds=1)
        pending.next_action_at = later
        await session.flush()
        assert await followup_caps.this_hour_of(session, box, later) == 0
        second = await forecast.forecast(session, Stage.SALES, days=1, back=0, now=DUE)
        assert second.followup_at == {box: later}
        assert [day.followups for day in second.days] == [1]

    async def test_zero_hourly_limit_keeps_pending_and_forecasts_no_slot(
        self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _, (pending,) = await _sales_box(session, 1)
        _policy(monkeypatch, MailPolicy(followup_per_sender_per_day=3, followup_gap_min=0))
        monkeypatch.setattr(cfg, "FOLLOWUP_PER_SENDER_PER_HOUR", 0)
        prediction = await forecast.forecast(session, Stage.SALES, days=2, back=0, now=DUE)
        assert prediction.followup_at == {}
        assert [day.followups for day in prediction.days] == [0, 0]
        report = await send_due(session, transport=NullTransport(), limit=5, now=DUE)
        assert (report.sent, report.postponed, report.capped.total()) == (0, 1, 0)
        await session.refresh(pending)
        assert pending.next_action_at == DUE + timedelta(hours=1)

    async def test_unknown_zone_keeps_counts_and_closed_window_moves_slot(
        self, session: AsyncSession
    ) -> None:
        box, _ = await _sales_box(session, 2)
        tomorrow = DUE + timedelta(days=1)
        window = SendWindow(
            days=frozenset({tomorrow.weekday()}),
            start=time(9),
            end=time(18),
            spread=timedelta(0),
        )
        policy = MailPolicy(window=window, followup_per_sender_per_day=3, followup_gap_min=0)
        unknown = await forecast._chains(session, Stage.SALES, policy, Clock(window), DUE, 2)
        daily, first = forecast._schedule(unknown, DUE, 2)
        assert first == {}
        assert daily.due == {DUE.date(): {box: 2}}
        assert daily.cap == 3
        clock = Clock(window, ZoneInfo("UTC"))
        known = await forecast._chains(session, Stage.SALES, policy, clock, DUE, 2)
        scheduled, first = forecast._schedule(known, DUE, 2)
        assert scheduled.due[DUE.date()] == {}
        assert scheduled.due[tomorrow.date()] == {box: 2}
        assert first == {box: tomorrow.replace(hour=9, minute=0, second=0, microsecond=0)}

    async def test_due_without_sender_has_no_exact_slot(
        self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _, (pending,) = await _sales_box(session, 1)
        pending.sender_id = None
        await session.flush()
        _policy(monkeypatch, MailPolicy(followup_per_sender_per_day=3, followup_gap_min=0))
        prediction = await forecast.forecast(session, Stage.SALES, days=2, back=0, now=DUE)
        assert prediction.followup_at == {}
        assert [day.followups for day in prediction.days] == [1, 0]
        report = await send_due(session, transport=NullTransport(), limit=5, now=DUE)
        assert (report.sent, report.postponed) == (0, 1)
        await session.refresh(pending)
        assert pending.next_action_at == DUE + timedelta(hours=1)

    async def test_long_sales_pause_does_not_change_other_boxes(
        self,
        session: AsyncSession,
    ) -> None:
        sales_box, (last,) = await _sales_box(session, 1)
        (donor,) = await _on_one_box(session, "other.example.test")
        assert donor.sender_id is not None
        last.sent_at = donor.sent_at = DUE - timedelta(minutes=10)
        await session.flush()
        policies = {
            Stage.SALES: MailPolicy(followup_per_sender_per_day=3, followup_gap_min=30),
            Stage.DONORS: stages.CURRENT,
        }
        rest = await followup_pace.Rest.load(session, DUE, policies=policies)
        assert rest.by_box[sales_box].cap == 3
        assert rest.by_box[donor.sender_id].cap == 5
        assert rest.by_box[donor.sender_id].gaps.pace.gap == timedelta(minutes=6)
        assert rest.busy(DUE) == {
            sales_box: last.sent_at + followup_pace.gaps(30).after(sales_box, last.id)
        }


@pytest.mark.usefixtures("filled_legal")
@pytest.mark.parametrize("stage", [Stage.DONORS, Stage.ADVERTISERS, Stage.SALES])
async def test_empty_policy_preserves_daily_plan_and_rest_across_midnight(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, stage: Stage
) -> None:
    """Прежний дневной счёт и общая пауза при переходе через полночь UTC."""
    monkeypatch.setattr(cfg, "AUTOSEND_DAYS", frozenset(range(7)))
    monkeypatch.setattr(cfg, "AUTOSEND_OPENS", time(9))
    monkeypatch.setattr(cfg, "AUTOSEND_CLOSES", time(18))
    monkeypatch.setattr(cfg, "AUTOSEND_ZONE", "UTC")
    _policy(monkeypatch, MailPolicy())
    box, letters = await _sales_box(session, 7)
    sender = await session.get(SenderModel, box)
    assert sender is not None
    sender.stage = stage
    for letter in letters:
        campaign = await session.get(CampaignModel, letter.campaign_id)
        assert campaign is not None
        campaign.stage = stage
    moment = DUE.replace(hour=23, minute=59, second=0, microsecond=0)
    last = letters.pop()
    last.next_action_at = None
    last.sent_at = moment - timedelta(minutes=1)
    await session.flush()
    expected = last.sent_at + timedelta(minutes=6) * (1 + 0.5 * followup_pace.seeded(box, last.id))
    assert expected.date() == moment.date() + timedelta(days=1)
    rest = await followup_pace.Rest.load(session, moment, policies={stage: MailPolicy()})
    assert rest.by_box[box].cap == 5
    assert rest.busy(moment) == {box: expected}
    prediction = await forecast.forecast(session, stage, days=3, back=0, now=moment)
    baseline = [5, 1, 0] if stage is Stage.SALES else [0, 5, 1]
    assert [day.followups for day in prediction.days] == baseline
    if stage is Stage.SALES:
        assert prediction.followup_at == {box: expected}
    report = await send_due(session, transport=NullTransport(), limit=6, now=moment)
    assert (report.sent, report.resting, report.free_at) == (0, 6, expected)
    for letter in letters:
        await session.refresh(letter)
        assert letter.next_action_at == expected
