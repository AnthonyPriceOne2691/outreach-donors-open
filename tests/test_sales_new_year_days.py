"""Новогодняя неделя продаж. Отчётные даты по Москве, дневной лимит писем по UTC.

31 декабря 23:30 и 1 января 00:30 по Москве соответствуют 20:30 и 21:30
одних суток UTC. В каждом месяце одно письмо и один ответ, за неделю по два.
Разбор ответов стоит 20 и 30 токенов соответственно, за неделю 50.
"""

from __future__ import annotations

import csv
import io
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from backend.features.core import stages, usage
from backend.features.core.domain import MessageStatus, ReplyKind, Stage, UsageProvider
from backend.features.core.models.ops import UsageRecordModel
from backend.features.core.models.outreach import MessageModel
from backend.features.letters import followups
from backend.features.outreach import limits
from backend.features.outreach.repository import OutreachRepository
from backend.features.runs.spending import SpendingRepository
from backend.features.sales import funnel, policy, weekly, weekly_counts, weekly_text
from backend.features.sales.funnel import Funnel, Period, Step
from backend.features.sales.weekly import Week, calendar_period
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from tests.test_sales_stage_bridge import (
    LEAD_EMAIL,
    SALES_BOX,
    FakeSalesMail,
    _first_letter_sent,
    _seen,
    _transports,
)
from tests.test_sales_weekly_rows import WeekRows

MOSCOW = ZoneInfo("Europe/Moscow")
DEC = datetime(2026, 12, 31, 23, 30, tzinfo=MOSCOW)
JAN = datetime(2027, 1, 1, 0, 30, tzinfo=MOSCOW)
DECEMBER = calendar_period(date(2026, 12, 1), date(2027, 1, 1))
JANUARY = calendar_period(date(2027, 1, 1), date(2027, 2, 1))
WEEK = Week(date(2026, 12, 28))
MONDAY = datetime(2027, 1, 3, 21, tzinfo=UTC)


def test_two_months_share_one_complete_moscow_week() -> None:
    assert DECEMBER.until == JANUARY.since == datetime(2026, 12, 31, 21, tzinfo=UTC)
    assert Week.containing(DEC) == Week.containing(JAN) == WEEK
    assert WEEK.words() == "28.12.2026–03.01.2027"
    assert WEEK.since == datetime(2026, 12, 27, 21, tzinfo=UTC)
    assert WEEK.until == MONDAY
    assert Week.last_complete(MONDAY - timedelta(seconds=1)) == Week(date(2026, 12, 21))
    assert Week.last_complete(MONDAY) == WEEK
    assert weekly.recent(MONDAY).count(WEEK) == 1


async def test_letters_and_replies_by_moscow_month_and_week(session: AsyncSession) -> None:
    rows = WeekRows(session)
    hypothesis = await rows.hypothesis("Переход года")
    december = await rows.lead(hypothesis, "one@dec.example.test", at=DEC)
    january = await rows.lead(hypothesis, "two@jan.example.test", at=JAN)
    for lead, moment, kind in ((december, DEC, "question"), (january, JAN, "interested")):
        await rows.letter(lead, step=0, status=MessageStatus.DELIVERED, at=moment)
        await rows.reply(
            lead,
            ReplyKind.HUMAN,
            at=moment,
            snapshot={"stage": "sales", "kind": kind, "waits": False},
        )

    for period, lead_id, kind in (
        (DECEMBER, december.lead_id, "question"),
        (JANUARY, january.lead_id, "interested"),
    ):
        assert await funnel.leads(session, Step.SENT, period) == [lead_id]
        assert await funnel.leads(session, Step.ANSWERED, period) == [lead_id]
        assert await funnel.letters(session, period) == {hypothesis: [1, 0, 0]}
        assert await weekly_counts.replies(session, period) == {hypothesis: {kind: 1}}
        board = await funnel.board(session, period)
        assert board.total == Funnel(sent=1, delivered=1, answered=1)

    report = await weekly.build(session, WEEK, now=MONDAY)
    assert report.total.steps == (2, 0, 0)
    assert report.total.answers == 2
    assert report.total.replies["question"] == report.total.replies["interested"] == 1
    assert report.total.funnel == Funnel(sent=2, delivered=2, answered=2)
    assert report.total.funnel == (await funnel.board(session, WEEK.period)).total
    assert await funnel.letters(session, WEEK.next.period) == {}
    assert await weekly_counts.replies(session, WEEK.next.period) == {}


async def _expense(session: AsyncSession, period: Period) -> dict[str, tuple[int, int]]:
    """Статьи журнала в границах отчёта. Письма и токены считаются раздельно."""
    articles = await SpendingRepository(session)._articles(
        period.holds(UsageRecordModel.created_at),
        UsageRecordModel.operation.in_(("letter_send", "sales_reply_kind")),
        by_stage=True,
    )
    return {item.operation: (item.units, item.calls) for item in articles}


async def test_expense_in_the_same_months_and_week(session: AsyncSession) -> None:
    repository = SpendingRepository(session)
    rows = WeekRows(session)
    hypothesis = await rows.hypothesis("Расход на границе года")
    # Проверяем также прежний договор общего накопительного счётчика.
    for moment, tokens, start in ((DEC, 20, DECEMBER.since), (JAN, 30, JANUARY.since)):
        lead = await rows.lead(hypothesis, f"lead{tokens}@expense.example.test", at=moment)
        await rows.letter(lead, step=0, status=MessageStatus.DELIVERED, at=moment)
        sent = usage.record(session, operation="letter_send", units=1)
        parsed = usage.model_row(session, operation="sales_reply_kind", tokens=tokens)
        sent.created_at = parsed.created_at = moment.astimezone(UTC)
        await session.flush()
        current = await repository.since_month_start(stages=(Stage.SALES,), now=moment)
        assert current.since == start
        assert current.units_by_provider == {UsageProvider.EMAIL: 1, UsageProvider.LLM: tokens}
        assert {item.stage: item.calls for item in current.by_stage} == {Stage.SALES: 1, None: 1}

    # В UTC оба события ещё декабрьские. Общий счётчик провайдеров сохраняет свой пояс.
    december_utc = datetime(2026, 12, 31, 20, 30, tzinfo=UTC)
    january_utc = datetime(2026, 12, 31, 21, 30, tzinfo=UTC)
    shared = await repository.since_month_start(stages=(Stage.SALES,), now=january_utc)
    assert shared.since == datetime(2026, 12, 1, tzinfo=UTC)
    assert shared.units_by_provider == {UsageProvider.EMAIL: 2, UsageProvider.LLM: 50}

    # Обе записи уже в базе. Отчёт сам определяет московский месяц по входному UTC.
    december = await weekly.month_expense(session, now=december_utc)
    january = await weekly.month_expense(session, now=january_utc)
    assert december == weekly_counts.Expense(letters=1, reply_calls=1, reply_tokens=20)
    assert january == weekly_counts.Expense(letters=1, reply_calls=1, reply_tokens=30)
    assert await weekly.month_expense(session, now=JAN) == january
    report = await weekly.build(session, WEEK, now=MONDAY)
    assert report.expense == weekly_counts.Expense(letters=2, reply_calls=2, reply_tokens=50)
    assert report.expense.letters == sum(report.total.steps)
    assert report.expense.reply_tokens == december.reply_tokens + january.reply_tokens
    following = await weekly.build(session, WEEK.next, now=WEEK.next.until)
    assert following.expense == weekly_counts.Expense()

    # Независимая сверка статей журнала с обеими границами периода.
    assert await _expense(session, DECEMBER) == {"letter_send": (1, 1), "sales_reply_kind": (20, 1)}
    assert await _expense(session, JANUARY) == {"letter_send": (1, 1), "sales_reply_kind": (30, 1)}
    assert await _expense(session, WEEK.period) == {
        "letter_send": (2, 2),
        "sales_reply_kind": (50, 2),
    }
    assert await _expense(session, WEEK.next.period) == {}


async def test_expense_in_report_sections_and_csv(session: AsyncSession) -> None:
    """В расход недели не входят остальные дни тех же двух месяцев."""
    rows = WeekRows(session)
    hypothesis = await rows.hypothesis("Расход в отчёте")
    events = (
        (WEEK.since - timedelta(microseconds=1), 70),
        (DEC, 20),
        (JAN, 30),
        (WEEK.until, 90),
    )
    for moment, tokens in events:
        lead = await rows.lead(hypothesis, f"lead@cost{tokens}.example.test", at=moment)
        await rows.letter(lead, step=0, status=MessageStatus.DELIVERED, at=moment)
        parsed = usage.model_row(session, operation="sales_reply_kind", tokens=tokens)
        parsed.created_at = moment.astimezone(UTC)
    await session.flush()

    report = await weekly.build(session, WEEK, now=MONDAY)
    assert report.expense == weekly_counts.Expense(2, 2, 50)
    assert report.expense_by_month == {
        date(2026, 12, 1): weekly_counts.Expense(1, 1, 20),
        date(2027, 1, 1): weekly_counts.Expense(1, 1, 30),
    }
    assert await weekly.month_expense(session, now=DEC) == weekly_counts.Expense(2, 2, 90)
    assert await weekly.month_expense(session, now=JAN) == weekly_counts.Expense(2, 2, 120)

    screen = weekly_text.sections(report, fold=True)
    sends = next(section for section in screen if section.key == "sends")
    expected = [
        "Расход за неделю — писем 2, разборов ответов 2, токенов 50",
        "Из них за 12.2026 — писем 1, разборов ответов 1, токенов 20",
        "Из них за 01.2027 — писем 1, разборов ответов 1, токенов 30",
    ]
    assert sends.lines[1:] == expected
    message = weekly_text.message(report)
    for line in expected:
        assert message.count(line) == 1
    table = csv.reader(io.StringIO(weekly_text.to_csv(report).decode("utf-8-sig")), delimiter=";")
    assert [row for row in table if row[0] == "расход"] == [
        ["расход", "Всего", "писем за неделю", "2"],
        ["расход", "Всего", "разборов ответов за неделю", "2"],
        ["расход", "Всего", "токенов за неделю", "50"],
        ["расход", "Всего", "писем за 12.2026 в пределах недели", "1"],
        ["расход", "Всего", "разборов ответов за 12.2026 в пределах недели", "1"],
        ["расход", "Всего", "токенов за 12.2026 в пределах недели", "20"],
        ["расход", "Всего", "писем за 01.2027 в пределах недели", "1"],
        ["расход", "Всего", "разборов ответов за 01.2027 в пределах недели", "1"],
        ["расход", "Всего", "токенов за 01.2027 в пределах недели", "30"],
    ]
    following = await weekly.build(session, WEEK.next, now=WEEK.next.until)
    assert following.expense == weekly_counts.Expense(1, 1, 90)
    assert following.expense_by_month == {}


async def test_first_letter_limit_resets_at_midnight_utc(session: AsyncSession) -> None:
    """В 00:30 Москвы лимит ещё выбран. В 03:00 Москвы начинаются новые сутки UTC."""
    rows = WeekRows(session)
    hypothesis = await rows.hypothesis("Дневной предел")
    box = await rows.box("box@daily.example.test")
    lead = await rows.lead(hypothesis, "one@daily-lead.example.test", at=DEC)
    letter = await rows.letter(lead, step=0, status=MessageStatus.SENT, at=DEC)
    letter.sender_id = box.id
    await session.flush()
    repository = OutreachRepository(session)
    midnight = datetime(2027, 1, 1, tzinfo=UTC)

    for now in (JAN.astimezone(UTC), midnight - timedelta(microseconds=1)):
        counts = await repository.sent_today(now=now, first_only=True)
        assert counts == {box.id: 1}
        blocked = limits.screen(
            [box], stage=Stage.SALES, sent_today=counts, domains={}, direction_limit=1, now=now
        )
        assert blocked.fit == ()
        assert blocked.refused[box.id].startswith(limits.DIRECTION_SPENT)

    counts = await repository.sent_today(now=midnight, first_only=True)
    assert counts == {}
    available = limits.screen(
        [box], stage=Stage.SALES, sent_today=counts, domains={}, direction_limit=1, now=midnight
    )
    assert available.fit == (box,)


async def test_january_first_followup_waits_for_friday_window_and_goes_once(
    session: AsyncSession, filled_legal: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Пятница 1 января разрешена штатной политикой продаж. Ночью окно закрыто."""
    monkeypatch.setattr(stages._SALES, "load", None)
    sales = FakeSalesMail(rules=policy.sales_policy(), zones=(None, "Europe/Moscow"))
    stages.register_sales(lambda: sales)
    first, _ = await _first_letter_sent(session)
    due = JAN.astimezone(UTC)
    first.next_action_at = due
    await session.flush()
    source = _transports()

    night = await followups.send_due(session, transport=source, limit=5, now=due)
    assert (night.sent, night.postponed, night.outside) == (0, 1, 1)
    assert _seen(source) == []
    await session.refresh(first)
    opening = datetime(2027, 1, 1, 9, tzinfo=MOSCOW)
    assert first.next_action_at is not None
    assert opening <= first.next_action_at < opening + timedelta(minutes=30)

    morning = datetime(2027, 1, 1, 6, 30, tzinfo=UTC)
    sent = await followups.send_due(session, transport=source, limit=5, now=morning)
    repeated = await followups.send_due(session, transport=source, limit=5, now=morning)
    assert (sent.sent, repeated.sent) == (1, 0)
    [outgoing] = _seen(source)
    assert (outgoing.to, outgoing.from_email) == (LEAD_EMAIL, SALES_BOX)
    await session.refresh(first)
    assert first.next_action_at is None
    query = select(MessageModel).where(
        MessageModel.thread_id == first.thread_id, MessageModel.step == 1
    )
    [second] = (await session.scalars(query)).all()
    assert (second.status, second.sent_at) == (MessageStatus.SENT, morning)
