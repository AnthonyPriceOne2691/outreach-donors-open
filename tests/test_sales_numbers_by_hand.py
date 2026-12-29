"""Строка 56. Ручная сверка двенадцати лидов на одной базе.

№   Гипотеза  Судьба                         Очередь Ушло Дошло Отказ Ответ Передан
01  A         ждёт первого письма                1     0     0     0     0     0
02  A         отправлено                         0     1     0     0     0     0
03  A         доставлено                         0     1     1     0     0     0
04  A         отказ доставки                     0     1     0     1     0     0
05  A         доставлено, добивка вернулась      0     1     0     1     0     0
06  A         ответ человека                     0     1     1     0     1     0
07  B         автоответ                          0     1     1     0     0     0
08  B         просит не писать                   0     1     1     0     1     0
09  B         ответ и передача                   0     1     1     0     1     1
10  B         ответ закрыт человеком             0     1     1     0     1     0
11  B         только добивка                     0     0     0     0     0     0
12  B         другой адрес компании №03          0     1     1     0     0     0
    A                                            1     5     2     2     1     0
    B                                            0     5     5     0     3     1
    Всего                                        1    10     7     2     4     1

Различия правил                       A   B   Всего
Первые письма                         5   5     10  Включая отказ доставки.
В пути                                1   0      1  Только №02, без доставки и отказа.
Добивки                               1   1      2  №05 и №11, без новых первых писем.
Ответы недели                         1   3      4  Включая отписку, без автомата и отказа.
Ждут человека                         0   0      0  Закрытие №10 сохраняет факт ответа.
Классификации KPI                     1   1      2  Только разобранные №06 и №09.
KPI считает события 1–27 декабря UTC. Все события таблицы лежат в одной неделе Москвы.

Календарная сверка выполняется отдельно на синтетических событиях.
Неделя 28.12.2026–03.01.2027 включает семь московских суток.
Полночь 1 января открывает январь, полночь 4 января открывает новую неделю.
Два воскресных лида ответили, один из них уже в понедельник.
В каждой неделе поступил один ответ. Доли по неделе первого письма — 100% и 0%.
Без отправленных первых писем доля не определена.
"""

from __future__ import annotations

import csv
import io
from datetime import UTC, date, datetime

from backend.features.core.domain import MessageStatus, ReplyKind
from backend.features.sales import (
    close_manual,
    funnel,
    kpi_totals,
    weekly,
    weekly_counts,
    weekly_text,
)
from backend.features.sales.funnel import Funnel, Step
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from tests.test_sales_funnel_rows import Lead
from tests.test_sales_weekly_rows import MSK, SETTLED, WeekRows

WEEK = weekly.Week(date(2026, 12, 14))
LOADED = datetime(2026, 12, 14, 10, tzinfo=MSK)
SENT = datetime(2026, 12, 15, 11, tzinfo=MSK)
LATER = datetime(2026, 12, 17, 12, tzinfo=MSK)
DECIDED = datetime(2026, 12, 18, 13, tzinfo=MSK)
BUILT = datetime(2026, 12, 21, 9, tzinfo=MSK)

# Независимые ожидания в порядке полей Funnel, затем письма по шагам и ответы недели.
EXPECTED = {
    "A": (Funnel(1, 5, 2, 2, 1, 0), (5, 1, 0), 1),
    "B": (Funnel(0, 5, 5, 0, 3, 1), (5, 1, 0), 3),
    "Всего": (Funnel(1, 10, 7, 2, 4, 1), (10, 2, 0), 4),
}
MEMBERS = {
    Step.QUEUED: (1,),
    Step.SENT: (2, 3, 4, 5, 6, 7, 8, 9, 10, 12),
    Step.DELIVERED: (3, 6, 7, 8, 9, 10, 12),
    Step.BOUNCED: (4, 5),
    Step.ANSWERED: (6, 8, 9, 10),
    Step.HANDED_OFF: (9,),
}
KPI = [(1, 0, 10), (2, 10, 0), (3, 2, 8), (4, 2, 8), (5, 0, 10)]


async def _people(rows: WeekRows, first: int, second: int) -> dict[int, Lead]:
    people = {}
    for number in range(1, 13):
        company = 3 if number == 12 else number
        people[number] = await rows.lead(
            first if number <= 6 else second,
            f"lead{number}@firm{company}.example.test",
            at=LOADED,
            company=f"Firm {company}",
        )
    assert people[3].domain_id == people[12].domain_id
    assert len({lead.lead_id for lead in people.values()}) == 12
    return people


async def _letters(rows: WeekRows, people: dict[int, Lead]) -> None:
    await rows.letter(people[1], step=0, status=MessageStatus.QUEUED, at=SENT)
    await rows.letter(people[2], step=0, status=MessageStatus.SENT, at=SENT)
    await rows.letter(people[4], step=0, status=MessageStatus.BOUNCED, at=SENT)
    for number in (3, 5, 6, 7, 8, 9, 10, 12):
        await rows.letter(people[number], step=0, status=MessageStatus.DELIVERED, at=SENT)
    await rows.letter(people[5], step=1, status=MessageStatus.BOUNCED, at=LATER)
    await rows.letter(people[11], step=1, status=MessageStatus.SENT, at=LATER)


async def _replies(rows: WeekRows, people: dict[int, Lead]) -> None:
    await rows.reply(people[4], ReplyKind.BOUNCE, at=LATER)
    await rows.reply(people[6], ReplyKind.HUMAN, at=LATER, snapshot=SETTLED)
    await rows.reply(people[7], ReplyKind.AUTO_REPLY, at=LATER)
    await rows.reply(people[8], ReplyKind.UNSUBSCRIBE, at=LATER)
    await rows.reply(people[9], ReplyKind.HUMAN, at=LATER, snapshot=SETTLED)
    await rows.hand_off(people[9], at=DECIDED)
    pending = await rows.reply(
        people[10],
        ReplyKind.HUMAN,
        at=LATER,
        snapshot={"stage": "sales", "kind": "parse_failed", "waits": True},
    )
    reply_id = pending.id
    closed = await close_manual.close(
        rows.session, people[10].thread_id, reply_id=reply_id, by="operator", now=DECIDED
    )
    assert closed.released == (reply_id,)
    assert closed.later == 0


async def _check_lists(
    session: AsyncSession, people: dict[int, Lead], first: int, second: int
) -> None:
    for step, numbers in MEMBERS.items():
        expected = sorted(people[n].lead_id for n in numbers)
        assert await funnel.leads(session, step, WEEK.period) == expected
        for hypothesis, group in ((first, range(1, 7)), (second, range(7, 13))):
            found = await funnel.leads(session, step, WEEK.period, hypothesis_id=hypothesis)
            assert found == sorted(people[n].lead_id for n in numbers if n in group)


def _check_report(report: weekly.WeeklyReport) -> None:
    numbers = {row.name: row.numbers for row in report.rows}
    assert set(numbers) == {"A", "B"}
    numbers["Всего"] = report.total
    for name, (path, steps, answers) in EXPECTED.items():
        found = numbers[name]
        assert found.funnel == path
        assert found.steps == steps
        assert found.answers == answers
        assert found.handed == path.handed_off
        assert found.dialogs.waiting == 0
    assert report.total.loaded == 12
    assert report.total.replies["question"] == 2
    assert report.total.replies["unsubscribe"] == 1
    assert report.total.replies["auto_reply"] == 1
    assert report.total.replies["unparsed"] == 1
    assert [lead.email for lead in report.leads] == ["lead9@firm9.example.test"]
    sections = {part.key: part.lines for part in weekly_text.sections(report, fold=True)}
    assert "лиды первого письма недели: отправлено — 10" in sections["sends"][0]
    assert len(sections["sends"]) == 1
    message = weekly_text.message(report)
    assert message.count("лиды первого письма недели: отправлено") == 1
    assert "первое письмо получили лидов" not in message
    assert "доля ответивших среди отправленных — 40%" in sections["replies"]
    assert "доставлено — 7, отказ — 2, в пути — 1" in sections["delivery"][0]
    assert "доставлено — 7, отказ — 2, в пути — 1" in message
    assert "ответов за неделю — 4" in sections["replies"][0]
    assert "ответили — 4, переданы — 1" in sections["replies"][1]


def _check_csv(report: weekly.WeeklyReport) -> None:
    data = weekly_text.to_csv(report).decode("utf-8-sig")
    rows = list(csv.reader(io.StringIO(data), delimiter=";"))
    assert rows[0] == ["раздел", "гипотеза", "показатель", "значение"]
    assert "первое письмо получили лидов" not in data
    shares = [
        (group, value)
        for part, group, key, value in rows[1:]
        if part == "ответы" and key == "доля ответивших среди отправленных"
    ]
    assert shares == [("A", "20%"), ("B", "60%"), ("Всего", "40%")]
    for name, (path, steps, answers) in EXPECTED.items():
        expected = {
            "в очереди лидов (воронка недели)": path.queued,
            "отправлено (лиды недели)": path.sent,
            "в пути (лиды недели)": {"A": 1, "B": 0, "Всего": 1}[name],
            "доставлено (лиды недели)": path.delivered,
            "отказ (лиды недели)": path.bounced,
            "ответили (лиды недели)": path.answered,
            "переданы (лиды недели)": path.handed_off,
            "писем, 1-й шаг": steps[0],
            "писем, 2-й шаг": steps[1],
            "писем, 3-й шаг": steps[2],
            "ответов за неделю": answers,
            "передано за неделю": path.handed_off,
            "ждут человека": 0,
        }
        for label, count in expected.items():
            values = [v for _, group, key, v in rows[1:] if group == name and key == label]
            assert values == [str(count)], (name, label)


async def test_sales_numbers_by_hand(session: AsyncSession) -> None:
    rows = WeekRows(session)
    first = await rows.hypothesis("A")
    second = await rows.hypothesis("B")
    people = await _people(rows, first, second)
    await _letters(rows, people)
    await _replies(rows, people)
    board = await funnel.board(session, WEEK.period)
    assert board.total == EXPECTED["Всего"][0]
    assert [(row.name, row.funnel) for row in board.rows] == [
        ("A", EXPECTED["A"][0]),
        ("B", EXPECTED["B"][0]),
    ]
    await _check_lists(session, people, first, second)
    report = await weekly.build(session, WEEK, now=BUILT)
    _check_report(report)
    _check_csv(report)
    result = await session.execute(text(kpi_totals.Q))
    assert [tuple(row) for row in result] == KPI


async def test_one_bounced_first_letter_is_sent_but_not_delivered(session: AsyncSession) -> None:
    """Одно первое письмо с отказом. Отправлено 1, доставлено 0, отказ 1, в пути 0."""
    rows = WeekRows(session)
    group = await rows.hypothesis("Один отказ")
    lead = await rows.lead(group, "bounce@one.example.test", at=LOADED)
    await rows.letter(lead, step=0, status=MessageStatus.BOUNCED, at=SENT)
    report = await weekly.build(session, WEEK, now=BUILT)
    assert report.total.funnel == Funnel(sent=1, delivered=0, bounced=1)
    assert report.total.steps == (1, 0, 0)
    screen = {part.key: part.lines for part in weekly_text.sections(report, fold=True)}
    sent = "лиды первого письма недели: отправлено — 1"
    delivery = "лиды первого письма недели: доставлено — 0, отказ — 1, в пути — 0"
    assert screen["sends"][0].startswith(f"{sent};")
    assert screen["delivery"][0] == delivery
    message = weekly_text.message(report)
    assert message.count(f"{sent};") == 1
    assert message.count(delivery) == 1
    assert "получили лидов" not in message
    data = weekly_text.to_csv(report).decode("utf-8-sig")
    assert "получили лидов" not in data
    table = list(csv.reader(io.StringIO(data), delimiter=";"))
    expected = [
        ("отправки", "отправлено (лиды недели)", "1"),
        ("доставляемость", "доставлено (лиды недели)", "0"),
        ("доставляемость", "отказ (лиды недели)", "1"),
        ("доставляемость", "в пути (лиды недели)", "0"),
    ]
    for name in ("Один отказ", "Всего"):
        for part, label, value in expected:
            found = [v for p, g, key, v in table[1:] if (p, g, key) == (part, name, label)]
            assert found == [value], (name, label)


async def test_non_chain_steps_do_not_move_funnel(session: AsyncSession) -> None:
    rows = WeekRows(session)
    group = await rows.hypothesis("Outside")
    lead = await rows.lead(group, "outside@firm.example.test", at=LOADED)
    for step in (-1, 3, 100):
        await rows.letter(lead, step=step, status=MessageStatus.BOUNCED, at=SENT)
    await rows.letter(lead, step=1, status=MessageStatus.QUEUED, at=LATER)
    assert (await funnel.board(session, WEEK.period)).total == Funnel()
    assert await funnel.letters(session, WEEK.period) == {}
    assert await funnel.leads(session, Step.QUEUED, WEEK.period) == []


NEW_YEAR = weekly.Week(date(2026, 12, 28))
JANUARY_NOW = datetime(2027, 1, 11, 9, tzinfo=MSK)


def _check_share(report: weekly.WeeklyReport, group: str, expected: str) -> None:
    label = "доля ответивших среди отправленных"
    screen = {part.key: part.lines for part in weekly_text.sections(report, fold=True)}
    assert f"{label} — {expected}" in screen["replies"]
    assert f"{label} — {expected}" in weekly_text.message(report)
    data = weekly_text.to_csv(report).decode("utf-8-sig")
    table = list(csv.reader(io.StringIO(data), delimiter=";"))
    shares = [(name, value) for part, name, key, value in table[1:] if key == label]
    assert shares == [(group, expected), ("Всего", expected)]


def test_new_year_week_has_seven_moscow_dates_and_both_years() -> None:
    assert NEW_YEAR.days == [
        date(2026, 12, 28),
        date(2026, 12, 29),
        date(2026, 12, 30),
        date(2026, 12, 31),
        date(2027, 1, 1),
        date(2027, 1, 2),
        date(2027, 1, 3),
    ]
    assert NEW_YEAR.since == datetime(2026, 12, 27, 21, tzinfo=UTC)
    assert NEW_YEAR.until == datetime(2027, 1, 3, 21, tzinfo=UTC)
    assert NEW_YEAR.period == funnel.Period(NEW_YEAR.since, NEW_YEAR.until)
    assert NEW_YEAR.words() == "28.12.2026–03.01.2027"
    assert weekly.Week.last_complete(datetime(2027, 1, 3, 21, tzinfo=UTC)) == NEW_YEAR
    assert NEW_YEAR.next.words() == "04.01–10.01"


async def test_moscow_week_separates_reply_events_from_sent_leads(session: AsyncSession) -> None:
    rows = WeekRows(session)
    group = await rows.hypothesis("Смена недели")
    sunday = datetime(2027, 1, 3, 23, 30, tzinfo=MSK)
    monday = datetime(2027, 1, 4, 0, 30, tzinfo=MSK)
    same = await rows.lead(group, "same@one.example.test", at=LOADED)
    late = await rows.lead(group, "late@two.example.test", at=LOADED)
    quiet = await rows.lead(group, "quiet@three.example.test", at=LOADED)
    await rows.letter(same, step=0, status=MessageStatus.DELIVERED, at=sunday)
    await rows.letter(late, step=0, status=MessageStatus.DELIVERED, at=sunday)
    await rows.reply(same, ReplyKind.HUMAN, at=sunday, snapshot=SETTLED)
    await rows.letter(quiet, step=0, status=MessageStatus.SENT, at=monday)
    await rows.reply(late, ReplyKind.UNSUBSCRIBE, at=monday)
    first = await weekly.build(session, NEW_YEAR, now=JANUARY_NOW)
    second = await weekly.build(session, NEW_YEAR.next, now=JANUARY_NOW)
    sunday_ids = sorted([same.lead_id, late.lead_id])
    assert await funnel.leads(session, Step.SENT, NEW_YEAR.period) == sunday_ids
    assert await funnel.leads(session, Step.ANSWERED, NEW_YEAR.period) == sunday_ids
    assert await funnel.leads(session, Step.SENT, NEW_YEAR.next.period) == [quiet.lead_id]
    assert await funnel.leads(session, Step.ANSWERED, NEW_YEAR.next.period) == []
    assert first.total.steps == (2, 0, 0)
    assert second.total.steps == (1, 0, 0)
    assert first.total.funnel == Funnel(sent=2, delivered=2, answered=2)
    assert second.total.funnel == Funnel(sent=1)
    assert first.total.answers == second.total.answers == 1
    assert first.total.replies["question"] == 1
    assert first.total.replies["unsubscribe"] == 0
    assert second.total.replies["question"] == 0
    assert second.total.replies["unsubscribe"] == 1
    _check_share(first, "Смена недели", "100%")
    _check_share(second, "Смена недели", "0%")
    screen = {part.key: part.lines for part in weekly_text.sections(first, fold=True)}
    assert "28.12.2026–03.01.2027 (Москва)" in screen["contacts"]
    assert "28.12.2026–03.01.2027 (пн–вс, Москва)" in weekly_text.message(first)
    data = weekly_text.to_csv(first).decode("utf-8-sig")
    table = list(csv.reader(io.StringIO(data), delimiter=";"))
    assert ["период", "Всего", "неделя по Москве", "28.12.2026–03.01.2027"] in table


async def test_december_and_last_day_end_at_moscow_midnight(session: AsyncSession) -> None:
    rows = WeekRows(session)
    group = await rows.hypothesis("Смена года")
    moments = (
        datetime(2026, 12, 1, 0, 0, tzinfo=MSK),
        datetime(2026, 12, 31, 23, 59, 59, 999999, tzinfo=MSK),
        datetime(2027, 1, 1, 0, 0, tzinfo=MSK),
    )
    ids = []
    for number, moment in enumerate(moments):
        lead = await rows.lead(group, f"one@boundary{number}.example.test", at=moment)
        ids.append(lead.lead_id)
        await rows.letter(lead, step=0, status=MessageStatus.DELIVERED, at=moment)
        await rows.reply(lead, ReplyKind.HUMAN, at=moment, snapshot=SETTLED)
    december = weekly.calendar_period(date(2026, 12, 1), date(2027, 1, 1))
    last_day = weekly.calendar_period(date(2026, 12, 31), date(2027, 1, 1))
    january = weekly.calendar_period(date(2027, 1, 1), date(2027, 2, 1))
    assert december.since == datetime(2026, 11, 30, 21, tzinfo=UTC)
    assert last_day.since == datetime(2026, 12, 30, 21, tzinfo=UTC)
    assert december.until == last_day.until == datetime(2026, 12, 31, 21, tzinfo=UTC)
    assert january.since == december.until
    assert await funnel.leads(session, Step.SENT, december) == [ids[0], ids[1]]
    assert await funnel.leads(session, Step.SENT, last_day) == [ids[1]]
    assert await funnel.leads(session, Step.SENT, january) == [ids[2]]
    assert await funnel.letters(session, december) == {group: [2, 0, 0]}
    assert await funnel.letters(session, last_day) == {group: [1, 0, 0]}
    assert await funnel.letters(session, january) == {group: [1, 0, 0]}
    assert await weekly_counts.replies(session, december) == {group: {"question": 2}}
    assert await weekly_counts.replies(session, last_day) == {group: {"question": 1}}
    assert await weekly_counts.replies(session, january) == {group: {"question": 1}}
    report = await weekly.build(session, NEW_YEAR, now=JANUARY_NOW)
    assert report.total.steps == (2, 0, 0)
    assert report.total.answers == 2


async def test_empty_share_differs_from_zero_answers(session: AsyncSession) -> None:
    rows = WeekRows(session)
    group = await rows.hypothesis("Доля")
    empty = await weekly.build(session, NEW_YEAR, now=JANUARY_NOW)
    lead = await rows.lead(group, "one@share.example.test", at=LOADED)
    await rows.letter(lead, step=0, status=MessageStatus.SENT, at=NEW_YEAR.since)
    sent = await weekly.build(session, NEW_YEAR, now=JANUARY_NOW)
    assert empty.total.steps == (0, 0, 0)
    assert sent.total.steps == (1, 0, 0)
    assert empty.total.answers == sent.total.answers == 0
    _check_share(empty, "Доля", "—")
    _check_share(sent, "Доля", "0%")
