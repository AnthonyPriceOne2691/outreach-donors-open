"""Недельный отчёт продаж — срез 6.3: восемь разделов функциями экранов (A1–A2 Spec 6.3).

A1 — числа отчёта равны функциям экранов за ту же неделю: воронки (`funnel.board`), гипотез
(`browse.hypotheses`), очереди (`queue.state`) — и сверены явно, числом; A2 — неделя без
данных: каждый раздел словами, нулём, а не пропуском. Граница недели — по Москве. A3 (Telegram
недоступен) и «один раз» — в `test_sales_weekly_jobs.py`, экран и CSV через API — в
`test_sales_weekly_api.py`. Строки базы — `test_sales_weekly_rows.py`.
"""

from __future__ import annotations

import csv
import io
from datetime import UTC, date, datetime

import pytest
from backend.config import outreach as outreach_cfg
from backend.config import sales as sales_cfg
from backend.features.core.domain import MessageStatus, ReplyKind, SenderStatus, Stage
from backend.features.core.models.outreach import SenderModel
from backend.features.ops import mail_watch
from backend.features.ops.alarms import Alarm, Concern, cause, no_cause
from backend.features.outreach import autopause, senders
from backend.features.sales import (
    browse,
    connection,
    funnel,
    handoff_console,
    handoff_kommo,
    queue,
    weekly,
    weekly_counts,
    weekly_text,
)
from backend.features.sales.funnel import Funnel
from backend.features.sales.models import HandoffKommo, HandoffTelegram, LeadStatus
from backend.features.sales.telegram import MAX_CHARS
from backend.features.sales.weekly import Week, WeeklyReport
from backend.features.sales.weekly_counts import AUTO, UNPARSED, Dialogs, kind_of
from backend.shared.spreadsheet import FORMULA_START
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from tests.test_sales_weekly_rows import BUILT, SETTLED, WEEK, WeekRows, msk

TITLES = [
    "Контакты",
    "Отправки",
    "Доставляемость",
    "Ответы",
    "Диалоги",
    "Лиды поимённо",
    "Проблемы",
    "План",
]
#: Ссылка, которую получил телемаркетолог, — выдуманная сделка.
DEAL = "https://crm.example.test/leads/detail/4417"


@pytest.fixture
def rows(session: AsyncSession) -> WeekRows:
    return WeekRows(session)


async def week_world(rows: WeekRows) -> tuple[int, int, int]:
    """Неделя с данными: две гипотезы на всех шагах, третья пустая, и всё, что рядом с неделей."""
    first = await rows.hypothesis("свои сайты")
    before = msk(26, month=2)
    await rows.loaded(first, "new@a1.example.test", at=msk(2), status=LeadStatus.NEW)
    await rows.loaded(first, "rej@a2.example.test", at=msk(3), status=LeadStatus.REJECTED)
    await rows.loaded(first, "rdy@a3.example.test", at=msk(4), status=LeadStatus.READY)
    await rows.loaded(first, "old@a4.example.test", at=before, status=LeadStatus.READY)
    warm = await rows.lead(first, "jane@warm.example.test", at=before, company="Warm Ltd")
    await rows.letter(warm, step=0, status=MessageStatus.DELIVERED, at=msk(2, 10))
    await rows.letter(warm, step=1, status=MessageStatus.DELIVERED, at=msk(5, 10))
    talks = {"stage": "sales", "kind": "wants_to_talk", "waits": False}
    await rows.reply(warm, ReplyKind.HUMAN, at=msk(6, 15), snapshot=talks)
    await rows.hand_off(warm, at=msk(6, 16), link=DEAL)
    dead = await rows.lead(first, "nobody@dead.example.test", at=msk(1, 8))
    await rows.letter(dead, step=0, status=MessageStatus.BOUNCED, at=msk(3, 11))
    late = await rows.lead(first, "late@late.example.test", at=before)
    await rows.letter(late, step=0, status=MessageStatus.DELIVERED, at=msk(24, 10, month=2))
    await rows.letter(late, step=1, status=MessageStatus.BOUNCED, at=msk(2, 9))
    quiet = await rows.lead(first, "quiet@quiet.example.test", at=before)
    await rows.letter(quiet, step=0, status=MessageStatus.DELIVERED, at=msk(22, month=2))
    await rows.reply(quiet, ReplyKind.HUMAN, at=msk(23, month=2), snapshot=SETTLED)
    talk = await rows.lead(first, "olga@talk.example.test", at=before)
    await rows.letter(talk, step=0, status=MessageStatus.DELIVERED, at=msk(1, 9, 30))
    await rows.reply(talk, ReplyKind.HUMAN, at=msk(4, 14))
    await rows.reply(talk, ReplyKind.BOUNCE, at=msk(4, 15))
    away = await rows.lead(first, "away@away.example.test", at=before)
    await rows.letter(away, step=0, status=MessageStatus.SENT, at=msk(5, 9))
    await rows.reply(away, ReplyKind.AUTO_REPLY, at=msk(5, 10))
    stop = await rows.lead(first, "stop@stop.example.test", at=before)
    await rows.letter(stop, step=0, status=MessageStatus.DELIVERED, at=msk(1, 23, 50))
    await rows.reply(stop, ReplyKind.UNSUBSCRIBE, at=msk(2, 8))
    second = await rows.hypothesis("англоязычные")
    inside = await rows.lead(second, "late@sunday.example.test", at=before)
    await rows.letter(inside, step=0, status=MessageStatus.DELIVERED, at=msk(7, 23, 30))
    outside = await rows.lead(second, "early@monday.example.test", at=before)
    await rows.letter(outside, step=0, status=MessageStatus.DELIVERED, at=msk(8, 0, 30))
    start = await rows.lead(second, "first@minute.example.test", at=before)
    await rows.letter(start, step=0, status=MessageStatus.DELIVERED, at=msk(1, 0, 10))
    failed = {"stage": "sales", "kind": "parse_failed", "waits": True}
    await rows.reply(start, ReplyKind.HUMAN, at=msk(3), snapshot=failed)
    fresh = await rows.lead(second, "fresh@queue.example.test", at=before)
    await rows.letter(fresh, step=0, status=MessageStatus.QUEUED, at=msk(6))
    empty = await rows.hypothesis("пустая")
    writing = await rows.box("box1@sales-one.example.test")
    paused = await rows.box("box2@sales-two.example.test", enabled=False)
    donors = await rows.box("box@donors.example.test", stage=Stage.DONORS)
    await rows.health(writing, "complaint", at=msk(3), detail="жалоба на спам")
    await rows.health(writing, "complaint", at=msk(27, month=2), detail="жалоба на спам")
    await rows.health(paused, "paused", at=msk(4), detail="жалоб 1 в окне 50 писем: пауза")
    await rows.health(donors, "complaint", at=msk(3), detail="жалоба на спам")
    return first, second, empty


async def _report(session: AsyncSession, week: Week = WEEK) -> WeeklyReport:
    return await weekly.build(session, week, now=BUILT)


# --- A1: все разделы заполнены, числа — функциями экранов -----------------------------------


async def test_a1_numbers_are_the_screens_numbers_for_the_same_week(
    session: AsyncSession, rows: WeekRows
) -> None:
    # A1: числа равны функциям экранов за тот же период
    first, second, empty = await week_world(rows)

    report = await _report(session)

    board = await funnel.board(session, WEEK.period)
    assert [(row.hypothesis_id, row.numbers.funnel) for row in report.rows] == [
        (row.hypothesis_id, row.funnel) for row in board.rows
    ]
    assert report.total.funnel == board.total
    states = {
        row.hypothesis.id: row.states for row in await browse.hypotheses(session, WEEK.period)
    }
    letters = await funnel.letters(session, WEEK.period)
    for row in report.rows:
        line = await queue.state(session, row.hypothesis_id)
        seen = states[row.hypothesis_id]
        assert (row.numbers.loaded, row.numbers.ready, row.numbers.rejected) == (
            sum(seen.values()),
            seen["ready"],
            seen["rejected"],
        )
        assert list(row.numbers.steps) == letters.get(row.hypothesis_id, [0, 0, 0])
        assert (row.numbers.unwritten, row.numbers.queued) == (line.unwritten, line.queued)
    assert [row.hypothesis_id for row in report.rows] == [first, second, empty]


async def test_a1_numbers_of_the_week_in_words(session: AsyncSession, rows: WeekRows) -> None:
    """Те же числа — явно: сверка с функцией экрана не прячет ошибку общего правила."""
    # A1: числа недели явно
    first, second, empty = await week_world(rows)

    report = await _report(session)

    by = {row.hypothesis_id: row.numbers for row in report.rows}
    one, two = by[first], by[second]
    assert (one.loaded, one.ready, one.rejected, one.cleaning) == (4, 2, 1, 1)
    assert one.funnel == Funnel(queued=0, sent=5, delivered=3, bounced=1, answered=3, handed_off=1)
    assert one.steps == (5, 2, 0)
    assert {kind: n for kind, n in one.replies.items() if n} == {
        "wants_to_talk": 1,
        "unsubscribe": 1,
        UNPARSED: 1,
        AUTO: 1,
    }
    assert (one.answers, one.handed, one.dialogs) == (3, 1, Dialogs(active=1, silent=1, waiting=1))
    assert (one.unwritten, one.queued) == (2, 0)
    assert two.funnel == Funnel(queued=1, sent=2, delivered=2, bounced=0, answered=1, handed_off=0)
    assert (two.steps, two.answers, two.dialogs) == ((2, 0, 0), 1, Dialogs(1, 0, 1))
    assert (two.unwritten, two.queued) == (0, 1)
    assert by[empty] == weekly.Numbers()
    assert report.total == one + two
    assert (report.mail.complaints, report.mail.boxes, report.mail.idle) == (1, 2, 1)
    [pause] = report.mail.pauses
    assert pause.box == "box2@sales-two.example.test"
    [lead] = report.leads
    assert (lead.company, lead.site, lead.email, lead.link) == (
        "Warm Ltd",
        "warm.example.test",
        "jane@warm.example.test",
        DEAL,
    )


async def test_a1_every_section_is_filled(session: AsyncSession, rows: WeekRows) -> None:
    # A1: все 8 разделов заполнены
    await week_world(rows)

    said = weekly_text.sections(await _report(session))

    assert [section.title for section in said] == TITLES
    assert all(section.lines and all(section.lines) for section in said)
    text = {section.key: "\n".join(section.lines) for section in said}
    assert "загружено за неделю — 4: готово к письмам — 2" in text["contacts"]
    assert "лиды первого письма недели: отправлено — 7" in text["sends"]
    assert text["sends"].count("лиды первого письма недели: отправлено") == 1
    assert "первое письмо получили лидов" not in text["sends"]
    assert "1-е — 7, 2-е — 2, 3-е — 0" in text["sends"]
    assert "доставлено — 5, отказ — 1" in text["delivery"]
    assert "ответов за неделю — 4: хочет говорить — 1" in text["replies"]
    assert "автоответов — 1" in text["replies"]
    assert "активных — 2 (было движение с начала недели), молчащих — 1" in text["dialogs"]
    assert f"Warm Ltd (warm.example.test) · jane@warm.example.test — {DEAL}" in text["leads"]
    assert (
        "Ящик box2@sales-two.example.test встал на паузу 04.03 12:00 по Москве" in text["problems"]
    )
    assert "жалоб на спам — 1, пауз ящиков — 1; сейчас не пишут ящиков — 1 из 2" in text["delivery"]
    assert "первых писем ждут отправки — 1, готовых лидов без письма — 2" in text["plan"]


# --- A2: неделя без данных — нули словами -----------------------------------------------------


async def test_a2_empty_week_says_every_section_with_zeros(
    session: AsyncSession, rows: WeekRows, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A2: неделя без ответов — «ответов: 0» словами, а не пропуск
    await rows.hypothesis("пустая")

    async def connected(_session: AsyncSession) -> list[str]:
        return []

    monkeypatch.setattr(connection, "missing", connected)

    report = await _report(session)
    said = weekly_text.sections(report)
    message = weekly_text.message(report)

    assert [section.title for section in said] == TITLES
    lines = {section.key: section.lines[0] for section in said}
    assert lines == {
        "contacts": "загружено за неделю — 0: готово к письмам — 0, отсеяно очисткой — 0, "
        "ждут очистки — 0",
        "sends": "лиды первого письма недели: отправлено — 0; писем по шагам цепочки: "
        "1-е — 0, 2-е — 0, 3-е — 0",
        "delivery": "лиды первого письма недели: доставлено — 0, отказ — 0, в пути — 0",
        "replies": "ответов за неделю — 0: хочет говорить — 0, вопрос — 0, интерес — 0, "
        "назвал другого — 0, не сейчас — 0, не интересно — 0, просит не писать — 0, "
        "вид не разобран — 0",
        "dialogs": "в диалоге лидов — 0: активных — 0 (было движение с начала недели), "
        "молчащих — 0; ждут человека — 0",
        "leads": "передано телемаркетологу за неделю — 0",
        "problems": "проблем — 0: тревог и сбоев нет",
        "plan": "очередь: первых писем ждут отправки — 0, готовых лидов без письма — 0",
    }
    assert said[-1].lines[1] == "разгон на 08.03–14.03: включённых ящиков продаж — 0, писать нечем"
    for number, title in enumerate(TITLES, start=1):
        assert f"\n{number}. {title}: " in message
    assert "4. Ответы: ответов за неделю — 0" in message


# --- граница недели — по Москве ------------------------------------------------------------------


async def test_week_ends_at_moscow_midnight_not_utc(session: AsyncSession, rows: WeekRows) -> None:
    """Воскресенье 23:30 по Москве — эта неделя (20:30 UTC), понедельник 00:30 — уже следующая,
    хотя по UTC ещё воскресенье; понедельник 00:10 — эта, хотя по UTC ещё прошлая."""
    hypothesis = await rows.hypothesis("граница")
    for email, at in (
        ("sun@a.example.test", msk(7, 23, 30)),
        ("mon@b.example.test", msk(8, 0, 30)),
        ("start@c.example.test", msk(1, 0, 10)),
    ):
        lead = await rows.lead(hypothesis, email, at=msk(20, month=2))
        await rows.letter(lead, step=0, status=MessageStatus.DELIVERED, at=at)

    report = await _report(session)

    assert (report.total.funnel.sent, report.total.steps) == (2, (2, 0, 0))
    assert (await _report(session, WEEK.next)).total.funnel.sent == 1


def test_week_of_a_moment_is_counted_by_moscow_time() -> None:
    sunday_late_utc = datetime(2027, 3, 7, 21, 30, tzinfo=UTC)  # понедельник 00:30 по Москве

    assert Week.containing(sunday_late_utc) == Week(date(2027, 3, 8))
    assert Week.last_complete(sunday_late_utc) == WEEK
    assert (WEEK.since.isoformat(), WEEK.until.isoformat()) == (
        "2027-03-01T00:00:00+03:00",
        "2027-03-08T00:00:00+03:00",
    )
    assert WEEK.words() == "01.03–07.03"
    assert weekly.recent(sunday_late_utc)[:2] == [WEEK, Week(date(2027, 2, 22))]


# --- план: разгон ящиков на неделю -------------------------------------------------------------


async def test_plan_runway_follows_warmup_domain_and_direction_limits(
    session: AsyncSession, rows: WeekRows, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Потолок первых писем по дням отправки — правилами экрана доменов: разгон ящика, лимит
    домена, выдержка домена, лимит направления; выключенный ящик и ящик доноров не пишут."""
    monkeypatch.setattr(senders, "WARMUP_STEPS", (7, 13, 19))
    monkeypatch.setattr(senders, "WARMUP_STEP_DAYS", 2)
    monkeypatch.setattr(outreach_cfg, "DIRECTION_LIMITS", {"sales": 37})
    monkeypatch.setattr(sales_cfg, "SEND_DAYS", frozenset(range(5)))
    started = datetime(2027, 3, 8, 0, 30, tzinfo=UTC)
    await rows.box("young@one.example.test", started=started)
    await rows.box("grown@one.example.test", cap=23)
    await rows.box("fresh@two.example.test", cap=11)
    await rows.box("off@one.example.test", enabled=False)
    await rows.box("donors@three.example.test", stage=Stage.DONORS)
    await rows.domain("one.example.test", limit=29)
    await rows.domain(
        "two.example.test", limit=17, young_until=datetime(2027, 3, 10, 15, tzinfo=UTC)
    )

    report = await _report(session)

    runway = report.plan.runway
    assert runway.boxes == 3
    assert [(day.day.day, day.letters) for day in runway.days] == [
        (8, 29),
        (9, 29),
        (10, 29),
        (11, 37),
        (12, 37),
    ]
    plan = {section.key: section.lines for section in weekly_text.sections(report)}["plan"]
    assert plan[1] == (
        "разгон на 08.03–14.03: ящиков продаж — 3, первых писем до — 161 "
        "(пн — 29, вт — 29, ср — 29, чт — 37, пт — 37)"
    )


# --- виды ответа --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("rule", "snapshot", "kind"),
    [
        (ReplyKind.HUMAN, {"stage": "sales", "kind": "question"}, "question"),
        (ReplyKind.HUMAN, {"stage": "sales", "kind": "parse_failed"}, UNPARSED),
        (ReplyKind.HUMAN, {"stage": "sales", "kind": None}, UNPARSED),
        (ReplyKind.HUMAN, None, UNPARSED),
        (ReplyKind.HUMAN, {"stage": "sales", "kind": "unsubscribe"}, "unsubscribe"),
        (ReplyKind.UNSUBSCRIBE, None, "unsubscribe"),
        (ReplyKind.AUTO_REPLY, None, AUTO),
        (ReplyKind.BOUNCE, None, None),
    ],
)
def test_reply_kind_of_the_report(
    rule: ReplyKind, snapshot: dict[str, object] | None, kind: str | None
) -> None:
    assert kind_of(rule, snapshot) == kind


# --- сообщение в группу: потолок Telegram ----------------------------------------------------------


async def test_long_lead_list_is_cut_to_fit_telegram_and_points_to_the_screen(
    session: AsyncSession, rows: WeekRows
) -> None:
    hypothesis = await rows.hypothesis("много лидов")
    for n in range(61):
        lead = await rows.lead(
            hypothesis, f"person{n}@lead{n}.example.test", at=msk(1), company=f"Company {n} " * 6
        )
        await rows.letter(lead, step=0, status=MessageStatus.DELIVERED, at=msk(2))
        await rows.hand_off(lead, at=msk(3, 10, n % 60))

    report = await _report(session)
    message = weekly_text.message(report)

    assert len(message) <= MAX_CHARS
    assert "передано телемаркетологу за неделю — 61" in message
    assert "— на экране отчёта" in message
    assert message.endswith(weekly_text.link(report.week))
    shown = {section.key: section for section in weekly_text.sections(report)}
    assert len(shown["leads"].lines) == 62, "экран показывает всех"


# --- выгрузка: те же числа ------------------------------------------------------------------------


async def test_csv_carries_the_same_numbers(session: AsyncSession, rows: WeekRows) -> None:
    first, _, _ = await week_world(rows)
    report = await _report(session)

    table = list(
        csv.reader(io.StringIO(weekly_text.to_csv(report).decode("utf-8-sig")), delimiter=";")
    )

    assert table[0] == list(weekly_text.CSV_HEAD)
    found = {(part, of, what): value for part, of, what, value in table[1:]}
    one = next(row for row in report.rows if row.hypothesis_id == first)
    for part, of, what, value in weekly_text.number_lines(one.name, one.numbers):
        assert found[(part, of, what)] == str(value)
    for part, of, what, value in weekly_text.number_lines("Всего", report.total):
        assert found[(part, of, what)] == str(value)
    assert found[("ответы", "свои сайты", "хочет говорить")] == "1"
    assert found[("доставляемость", "Всего", "жалоб на спам")] == "1"


@pytest.mark.parametrize("start", FORMULA_START)
async def test_csv_cell_that_looks_like_a_formula_is_inert(
    session: AsyncSession, rows: WeekRows, start: str
) -> None:
    """Любое начало из общего правила выгрузок: своя копия списка теряла перевод строки."""
    hypothesis = await rows.hypothesis("формулы")
    company = f"{start}HYPERLINK(1)"
    lead = await rows.lead(hypothesis, "x@formula.example.test", at=msk(1), company=company)
    await rows.hand_off(lead, at=msk(2))

    table = weekly_text.to_csv(await _report(session)).decode("utf-8-sig")

    lines = csv.reader(io.StringIO(table), delimiter=";")
    [cell] = [line[2] for line in lines if "formula.example.test" in line[2]]
    assert cell.startswith(f"'{company} (formula.example.test)")


# --- проблемы: стоит ли проблема внимания — словами тревог ---------------------------------


def _paused(report: WeeklyReport) -> weekly.Problem:
    [problem] = [item for item in report.problems if "встал на паузу" in item.title]
    return problem


async def test_a_box_still_on_pause_is_a_cause_in_every_view(
    session: AsyncSession, rows: WeekRows
) -> None:
    """Пауза недели, ящик всё ещё не пишет: пометка та же, что в тревоге аутрича, — на экране, в
    сообщении группе и в выгрузке."""
    await week_world(rows)

    report = await _report(session)

    assert _paused(report).concern is autopause.PAUSED
    assert autopause.PAUSED.words in "\n".join(weekly_text.sections(report)[6].lines)
    assert autopause.PAUSED.words in weekly_text.message(report)
    assert autopause.PAUSED.words in weekly_text.to_csv(report).decode("utf-8-sig")


async def test_a_box_that_writes_again_is_no_cause_any_more(
    session: AsyncSession, rows: WeekRows
) -> None:
    """Событие недели остаётся в отчёте, а повода уже нет: ящик снова пишет."""
    await week_world(rows)
    box = await session.scalar(
        select(SenderModel).where(SenderModel.email == "box2@sales-two.example.test")
    )
    assert box is not None
    box.enabled, box.status = True, SenderStatus.FREE
    await session.flush()

    assert _paused(await _report(session)).concern is weekly.BOX_BACK


async def test_every_kind_of_problem_has_its_mark(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Тревога сторожа — со своей пометкой, передача — с пометкой своего отказа, остальное — своими
    словами: у каждой проблемы есть, что сказать о поводе."""
    mark = no_cause("исход придёт сам")
    seen = Alarm(code="a", title="Тревога", detail="подробности", concern=mark)

    async def alarms(*_: object, **__: object) -> list[Alarm]:
        return [seen]

    async def missing(_: AsyncSession) -> list[str]:
        return ["нет ящика"]

    async def waiting(_: AsyncSession) -> list[handoff_console.Waiting]:
        return [
            handoff_console.Waiting(
                7, 1, "a@b.example.test", "Acme", 3, state, "отказ", None, 1, HandoffTelegram.SENT
            )
            for state in (HandoffKommo.UNCONFIRMED, HandoffKommo.FAILED)
        ]

    async def undelivered(*_: object) -> tuple[int, int]:
        return 2, 3

    monkeypatch.setattr(mail_watch, "alarms", alarms)
    monkeypatch.setattr(connection, "missing", missing)
    monkeypatch.setattr(handoff_console, "waiting", waiting)
    monkeypatch.setattr(weekly_counts, "undelivered", undelivered)
    mail = weekly_counts.Mail(0, [], 0, 0)

    found = await weekly._problems(session, WEEK.period, now=BUILT, mail=mail)

    assert [problem.concern for problem in found] == [
        mark,
        weekly.NOT_READY,
        handoff_kommo.REFUSALS[HandoffKommo.UNCONFIRMED],
        handoff_kommo.REFUSALS[HandoffKommo.FAILED],
        weekly.LEADS_LOST,
        weekly.DRAFTS_UNTOLD,
    ]


def test_the_line_of_a_problem_ends_with_its_mark() -> None:
    mark = cause("работа стоит", "сделать что-то")

    with_dot = weekly.Problem("Стоит", "подробности.", mark, now=True)
    without = weekly.Problem("Стоит", "подробности", None)

    assert weekly_text.problem_line(with_dot) == f"Стоит (сейчас): подробности. {mark.words}"
    assert weekly_text.problem_line(without) == "Стоит: подробности"


# --- похожие проблемы: на экране — одной строкой, в группе и в CSV — каждая своей -----------------


def _pause(day: int, concern: Concern, *, now: bool = False) -> weekly.Problem:
    """Выдуманная пауза ящика — того вида, что складывает экран."""
    title = f"Ящик box{day}@sales.example.test встал на паузу 0{day}.03 10:00 по Москве"
    return weekly.Problem(title, "отказов 3 в окне 50 писем: пауза", concern, now, weekly.PAUSES)


def test_the_screen_folds_only_alike_problems_without_a_cause() -> None:
    """Аудит «Отчёта» 10.11.2026: шесть почти одинаковых строк о паузах. Складываются один вид, одна
    пометка, одно «сейчас» и без повода — на месте первой; повод, другая пометка и проблема без вида
    — каждая своей строкой. Строки сложенных — подробностями, ничего не теряется."""
    lifted = [_pause(day, weekly.BOX_BACK) for day in (1, 3)]
    stuck = _pause(2, autopause.PAUSED)
    other = _pause(4, no_cause("другая пометка"))
    current = [_pause(day, weekly.BOX_BACK, now=True) for day in (5, 6)]
    ready = weekly.Problem("Отправка продаж не готова", "нет ящика", weekly.NOT_READY, now=True)
    plain = weekly.Problem("Без вида", "подробности", weekly.BOX_BACK)
    problems = [ready, lifted[0], stuck, *current, lifted[1], other, plain]

    said = weekly_text._problems(problems, None, fold=True)

    lines = [weekly_text.problem_line(problem) for problem in problems]
    assert said.lines == [
        "проблем — 8",
        lines[0],
        f"Паузы ящиков — 2. {weekly.BOX_BACK.words}",
        lines[2],
        f"Паузы ящиков (сейчас) — 2. {weekly.BOX_BACK.words}",
        lines[6],
        lines[7],
    ]
    assert said.details == [[], [], [lines[1], lines[5]], [], [lines[3], lines[4]], [], []]
    assert said.cause_lines == [1, 3]


def test_the_group_message_keeps_each_problem_on_its_own_line() -> None:
    lifted = [_pause(day, weekly.BOX_BACK) for day in (1, 2)]

    said = weekly_text._problems(lifted, None, fold=False)

    assert said.lines == ["проблем — 2", *(weekly_text.problem_line(item) for item in lifted)]
    assert (said.details, said.cause_lines) == ([], [])


def test_a_capped_list_marks_only_the_lines_it_shows() -> None:
    """Под потолком строка «ещё N» — без подробностей и без пометки, даже если за ней повод."""
    lifted = [_pause(day, weekly.BOX_BACK) for day in (1, 2)]
    first = weekly.Problem("Первая", "подробности", weekly.NOT_READY, now=True)
    last = weekly.Problem("Последняя", "подробности", weekly.LEADS_LOST)

    said = weekly_text._problems([first, *lifted, last], 2, fold=True)

    assert said.lines == [
        "проблем — 4",
        weekly_text.problem_line(first),
        f"Паузы ящиков — 2. {weekly.BOX_BACK.words}",
        "ещё 1 — на экране отчёта",
    ]
    assert said.details == [[], [], [weekly_text.problem_line(item) for item in lifted]]
    assert said.cause_lines == [1]


async def test_the_screen_folds_lifted_pauses_the_message_and_csv_keep_each(
    session: AsyncSession, rows: WeekRows
) -> None:
    """Неделя с базой: снятые паузы ящика — одной строкой экрана, пауза ящика, который всё ещё
    стоит, — своей и в `cause_lines`; в сообщении группе и в CSV — каждая пауза своей строкой."""
    await week_world(rows)
    back = await rows.box("back@sales-three.example.test")
    for day in (2, 3, 5):
        await rows.health(back, "paused", at=msk(day), detail="отказов 3 в окне 50 писем: пауза")

    report = await _report(session)

    lifted = [item for item in report.problems if "back@sales-three" in item.title]
    [stuck] = [item for item in report.problems if "box2@sales-two" in item.title]
    screen = weekly_text.sections(report, fold=True)[6]
    folded = f"{weekly.PAUSES} — 3. {weekly.BOX_BACK.words}"
    at = screen.lines.index(folded)
    assert screen.details[at] == [weekly_text.problem_line(item) for item in lifted]
    assert screen.lines[0] == f"проблем — {len(report.problems)}"
    assert screen.lines.index(weekly_text.problem_line(stuck)) in screen.cause_lines
    marked = {index for index, line in enumerate(screen.lines) if "Есть повод" in line}
    assert set(screen.cause_lines) == marked, "на виду — ровно строки с поводом"
    flat = weekly_text.sections(report)[6]
    message = weekly_text.message(report)
    assert flat.details == []
    assert folded not in flat.lines
    assert folded not in message
    for item in lifted:
        assert weekly_text.problem_line(item) in flat.lines
        assert weekly_text.problem_line(item) in message
    table = weekly_text.to_csv(report).decode("utf-8-sig")
    assert table.count("Ящик back@sales-three.example.test встал на паузу") == 3
