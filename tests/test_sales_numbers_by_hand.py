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
Добивки                               1   1      2  №05 и №11, без новых первых писем.
Ответы недели                         1   3      4  Включая отписку, без автомата и отказа.
Ждут человека                         0   0      0  Закрытие №10 сохраняет факт ответа.
Классификации KPI                     1   1      2  Только разобранные №06 и №09.
KPI считает события 1–27 декабря UTC. Все события лежат также в одной неделе Москвы.
"""

from __future__ import annotations

import csv
import io
from datetime import date, datetime

from backend.features.core.domain import MessageStatus, ReplyKind
from backend.features.sales import close_manual, funnel, kpi_totals, weekly, weekly_text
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
    assert "лидов с отправленным первым письмом — 10" in sections["sends"][0]
    assert "доставлено — 7, отказ — 2" in sections["delivery"][0]
    assert "ответов за неделю — 4" in sections["replies"][0]
    assert "ответили — 4, переданы — 1" in sections["replies"][1]


def _check_csv(report: weekly.WeeklyReport) -> None:
    data = weekly_text.to_csv(report).decode("utf-8-sig")
    rows = list(csv.reader(io.StringIO(data), delimiter=";"))
    assert rows[0] == ["раздел", "гипотеза", "показатель", "значение"]
    for name, (path, steps, answers) in EXPECTED.items():
        expected = {
            "в очереди лидов (воронка недели)": path.queued,
            "лидов с отправленным первым письмом": path.sent,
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
