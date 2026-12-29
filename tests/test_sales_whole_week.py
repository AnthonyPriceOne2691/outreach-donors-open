"""№2900. Двенадцать синтетических лидов от общего списка до недельного отчёта.

Сайты 1 и 2 рассматриваются в обоих сегментах. При смене цены во время
работы модели прежнее письмо блокируется и обновляется на том же месте.
Готовность всех двенадцати писем проверяем отдельно от недели с отказом модели.
"""

from __future__ import annotations

import socket
from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime, time, timedelta
from functools import partial

import httpx
import pytest
from backend.config import outreach as outreach_cfg
from backend.config import sales as sales_cfg
from backend.features.core import usage
from backend.features.core.domain import MessageStatus, ReplyKind
from backend.features.core.models.outreach import MessageModel, ReplyModel, ThreadModel
from backend.features.letters import followups
from backend.features.letters.compose import Rendered
from backend.features.letters.rewrite import Personalization, RewriteResult
from backend.features.letters.sending import NotReadyError
from backend.features.replies.inbound import Incoming
from backend.features.replies.pipeline import Inbox
from backend.features.sales import (
    autobuild,
    autosend,
    autosend_window,
    clean_write,
    handoff,
    hypotheses,
    intake,
    mail,
    queue,
    segment_judge,
    stoplist,
    weekly,
    weekly_counts,
)
from backend.features.sales.hypothesis_countries import CountryPolicy
from backend.features.sales.kommo import KommoFixture
from backend.features.sales.models import (
    HandoffKommo,
    HandoffTelegram,
    LeadStatus,
    SalesHandoffModel,
    SalesLeadModel,
    SalesThreadModel,
)
from backend.features.sales.replies import SalesReplies
from backend.features.sales.reply_kind import KindFound, SalesKind
from backend.features.sales.segment_facts import Place
from backend.features.sales.segment_models import Lane
from backend.features.sales.segment_scope import Scope
from backend.features.sales.verifier import FixtureVerifier
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from tests import test_sales_resume_replay as replay
from tests import test_sales_send_world as w
from tests.test_sales_cap_refusal import WORDS
from tests.test_sales_handoff import Alerts, alerts, api, deps, http
from tests.test_sales_reply_routing import FakeClassifier
from tests.test_sales_segment_place import AUSTRIA
from tests.test_sales_send import _seen, _transports
from tests.test_sales_telegram import Recorder

__all__ = ["alerts", "api", "http"]

START = replay.START.replace(hour=10)
NUMBERS = range(1, 13)
GERMAN_SITE = replace(AUSTRIA, served=(Place(("DE",), "Lieferung nach Deutschland"),), only="")


def _email(number: int) -> str:
    return f"lead{number}@firm{number}.example.test"


def _table() -> intake.Table:
    rows = ["Email;Name;Company;Website;Country"]
    for n in NUMBERS:
        country = "AT" if n == 2 else "DE"
        rows.append(f"{_email(n)};Jane Example;Firm {n};firm{n}.example.test;{country}")
    return intake.read_bytes("\n".join(rows).encode(), "week.csv")


def _segment(table: intake.Table, description: str, parity: int) -> intake.Preview:
    scope = Scope(frozenset(description.split()), frozenset({"own"}))
    given = intake.defaults("en")
    source = intake.preview(table, given=given)
    assert len(source.leads) == source.rows == 12
    assert not source.problems
    selected = [table.records[0]]
    decisions = []
    for n, lead in enumerate(source.leads, start=1):
        if n > 2 and n % 2 != parity:
            continue
        facts = AUSTRIA if n == 2 else GERMAN_SITE
        verdict = segment_judge.settle(
            host=lead.domain,
            policy=CountryPolicy(),
            scope=scope,
            said=segment_judge.Said(facts),
        )
        if n <= 2:
            decisions.append((verdict.lane, verdict.rule))
        if verdict.lane is Lane.ACCEPT:
            selected.append(table.records[n])
    accepted = (Lane.ACCEPT, "segment_market")
    second = (Lane.REJECT, "only_elsewhere") if parity else accepted
    assert decisions == [accepted, second]
    return intake.preview(intake.Table(table.source, selected), given=given)


async def _load(session: AsyncSession, first: int) -> tuple[int, dict[str, int]]:
    a = await hypotheses.edit(session, first, name="Неделя А", description="DE")
    b = await hypotheses.add(session, "Неделя Б", "DE AT")
    assert a.description == "DE"
    assert b.description == "DE AT"
    table = _table()
    odd = _segment(table, a.description, 1)
    even = _segment(table, b.description, 0)
    assert (odd.rows, even.rows) == (6, 7)
    assert await intake.load(session, odd, a.id, author_id=None) == 6
    assert not odd.problems
    assert await intake.load(session, even, b.id, author_id=None) == 6
    reason = f"уже есть в другой гипотезе №{a.id}"
    assert even.problems == [intake.Problem(2, reason, _email(1))]
    expected = {_email(n): a.id if n % 2 else b.id for n in NUMBERS}
    leads = list(await session.scalars(select(SalesLeadModel)))
    assert len(leads) == 12
    assert {lead.email: lead.hypothesis_id for lead in leads} == expected
    assert all(lead.status is LeadStatus.NEW for lead in leads)
    assert len({lead.domain_id for lead in leads}) == 12
    # Синтетические исходы проверки адресов записывает штатный обработчик партии.
    await clean_write.write(
        session, [{clean_write.LEAD_ID: lead.id, "status": LeadStatus.READY} for lead in leads]
    )
    assert all(lead.status is LeadStatus.READY for lead in leads)
    return b.id, {lead.email: lead.id for lead in leads}


class _PriceChange(w.CorridorRewriter):
    changed = False

    async def rewrite(
        self, rendered: Rendered, about: Personalization, *, hint: str | None = None
    ) -> RewriteResult:
        if about.host == "firm3.example.test" and not self.changed:
            assert "$25" in rendered.body
            assert self.session is not None
            await replay._price(self.session, 35)
            self.changed = True
        return await super().rewrite(rendered, about, hint=hint)


async def _build_first(session: AsyncSession, first: int, third: int) -> int:
    await replay._price(session, 25)
    writer = _PriceChange(session=session)
    initial = await queue.build(session, writer, hypothesis_id=first, limit=1, only=(third,))
    assert writer.changed
    assert initial.stopped is None
    assert (initial.prepared, initial.refreshed) == (1, 0)
    statement = (
        select(MessageModel)
        .join(SalesThreadModel, SalesThreadModel.thread_id == MessageModel.thread_id)
        .where(SalesThreadModel.lead_id == third)
    )
    [old] = await session.scalars(statement)
    number = old.id
    assert old.body is not None
    assert "$25" in old.body
    counted = await autobuild.queued(session)
    assert counted.redo == counted.stale_price == {number}
    assert not counted.ready
    with pytest.raises(NotReadyError, match="старая цена"):
        await mail.check(session, old)
    rebuilt = await queue.build(session, writer, hypothesis_id=first, limit=6)
    assert rebuilt.stopped is None
    assert (rebuilt.prepared, rebuilt.refreshed) == (5, 1), rebuilt.waiting
    [fresh] = await session.scalars(statement.execution_options(populate_existing=True))
    assert fresh.id == number
    assert fresh.body is not None
    assert "$35" in fresh.body
    assert "$25" not in fresh.body
    await mail.check(session, fresh)
    return number


async def _check_queue(
    session: AsyncSession, first: int, second: int, ids: dict[str, int], third_message: int
) -> None:
    campaigns = {}
    for hypothesis_id in (first, second):
        again = await queue.build(session, w.NoRewrite(), hypothesis_id=hypothesis_id, limit=6)
        assert again.stopped is None
        assert (again.prepared, again.refreshed) == (0, 0)
        assert again.waiting[queue.UP_TO_DATE] == 6
        campaigns[hypothesis_id] = again.campaign_id
        state = await queue.state(session, hypothesis_id)
        assert (state.queued, state.stage_queued, state.unwritten) == (6, 12, 0)
    assert campaigns[first] != campaigns[second]
    query = (
        select(MessageModel, SalesLeadModel)
        .join(SalesThreadModel, SalesThreadModel.thread_id == MessageModel.thread_id)
        .join(SalesLeadModel, SalesLeadModel.id == SalesThreadModel.lead_id)
        .execution_options(populate_existing=True)
    )
    rows = (await session.execute(query)).tuples().all()
    assert len(rows) == 12
    assert {lead.email: lead.id for _, lead in rows} == ids
    assert len({msg.thread_id for msg, _ in rows}) == 12
    expected = {_email(n): first if n % 2 else second for n in NUMBERS}
    assert {lead.email: lead.hypothesis_id for _, lead in rows} == expected
    assert {lead.email: msg.id for msg, lead in rows}[_email(3)] == third_message
    for msg, lead in rows:
        assert msg.campaign_id == campaigns[expected[lead.email]]
        assert msg.domain_id == lead.domain_id
        assert (msg.status, msg.step, msg.sent_at) == (MessageStatus.QUEUED, 0, None)
        assert msg.body is not None
        assert "$35" in msg.body
        assert "$25" not in msg.body
        assert "$25" not in (msg.subject or "")
        await mail.check(session, msg)
    counted = await autobuild.queued(session)
    assert counted.ready == {msg.id for msg, _ in rows}
    assert not counted.redo
    assert not counted.stale_price
    window = await autosend_window.in_window(session, START)
    assert set(window.ids) == counted.ready


async def test_whole_week_from_list_to_queue(
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    http: httpx.AsyncClient,
    api: Recorder,
    alerts: Alerts,
) -> None:
    await session.connection()
    monkeypatch.setattr(socket, "getaddrinfo", replay._forbidden)
    monkeypatch.setattr(socket.socket, "connect", replay._forbidden)
    monkeypatch.setattr(socket.socket, "connect_ex", replay._forbidden)
    source = _transports()  # NullTransport тестов продаж.
    crm = KommoFixture()
    world = await w.world(session, monkeypatch)
    first = world.hypothesis_id
    second, ids = await _load(session, first)
    third_message = await _build_first(session, first, ids[_email(3)])
    built = await queue.build(session, w.CorridorRewriter(), hypothesis_id=second, limit=6)
    assert built.stopped is None
    assert (built.prepared, built.refreshed) == (6, 0), built.waiting
    await _check_queue(session, first, second, ids, third_message)
    for at in (START, START + timedelta(minutes=10)):
        work = deps(http, alerts, crm, at=at)
        due = await handoff.due(session, now=at)
        for number in due:
            await handoff.process(session, number, work)
        assert due == []
    assert not crm.leads
    assert not api.seen
    assert not alerts
    assert not _seen(source)


MONDAY = datetime(2027, 3, 1, 9, tzinfo=UTC)
REPORT_AT = MONDAY + timedelta(days=7, hours=-3)
FIRSTS = (1, 2, 3, 6, 7, 8, 9, 10, 11, 12)
SILENT = (1, 2, 3, 9, 10, 11, 12)


class _Capped(w.CorridorRewriter):
    async def rewrite(
        self, rendered: Rendered, about: Personalization, *, hint: str | None = None
    ) -> RewriteResult:
        assert about.host == "firm4.example.test"
        raise usage.LlmCapExceededError(WORDS)


async def _close_address(session: AsyncSession, number: int) -> None:
    email = _email(number)
    result = await stoplist.add(session, stoplist.read_text(email), author="week", note=None)
    assert (result.added, result.closed) == (1, 1)
    assert email in {entry.email for entry in await stoplist.rows(session)}
    status = await session.scalar(
        select(SalesLeadModel.status).where(SalesLeadModel.email == email)
    )
    assert status is LeadStatus.REJECTED
    await session.commit()


async def _week_queue(session: AsyncSession, first: int) -> tuple[int, dict[str, int]]:
    second, ids = await _load(session, first)
    await _build_first(session, first, ids[_email(3)])
    others = tuple(ids[_email(n)] for n in (2, 6, 8, 10, 12))
    built = await queue.build(
        session, w.CorridorRewriter(), hypothesis_id=second, limit=5, only=others
    )
    assert (built.prepared, built.stopped) == (5, None), built.waiting
    capped = await queue.build(
        session, _Capped(), hypothesis_id=second, limit=1, only=(ids[_email(4)],)
    )
    assert (capped.prepared, capped.refreshed, capped.stopped) == (0, 0, WORDS)
    query = select(SalesThreadModel.lead_id).join(
        MessageModel, MessageModel.thread_id == SalesThreadModel.thread_id
    )
    assert sorted(await session.scalars(query)) == sorted(ids[_email(n)] for n in NUMBERS if n != 4)
    await _close_address(session, 5)
    return second, ids


def _week_settings(monkeypatch: pytest.MonkeyPatch, world: w.World) -> None:
    replay._settings(monkeypatch)
    monkeypatch.setattr(sales_cfg, "ENABLED", True)
    monkeypatch.setattr(sales_cfg, "AUTOSEND", True)
    monkeypatch.setattr(sales_cfg, "SEND_DAYS", frozenset(range(5)))
    monkeypatch.setattr(sales_cfg, "SEND_OPENS", time(9))
    monkeypatch.setattr(sales_cfg, "SEND_CLOSES", time(17))
    monkeypatch.setattr(sales_cfg, "AUTOSEND_GAP_MIN", 10)
    monkeypatch.setattr(autosend, "SPREAD", 0.0)
    monkeypatch.setattr(outreach_cfg, "direction_limit", lambda stage: 20)
    monkeypatch.setattr(outreach_cfg, "direction_unread", lambda stage: None)
    monkeypatch.setattr(outreach_cfg, "FOLLOWUP_PER_SENDER_PER_DAY", 20)
    monkeypatch.setattr(outreach_cfg, "FOLLOWUP_PER_SENDER_PER_HOUR", 6)
    monkeypatch.setattr(outreach_cfg, "FOLLOWUP_GAP_MIN", 10)
    box = world.sales_box
    box.daily_cap = 20
    box.warmup_started_at = MONDAY - timedelta(days=60)
    box.warmup_first_sent_at = MONDAY - timedelta(days=60)


async def _reply(
    session: AsyncSession, lead_id: int, number: int, kind: SalesKind, words: str, at: datetime
) -> list[int]:
    query = (
        select(MessageModel)
        .join(SalesThreadModel, SalesThreadModel.thread_id == MessageModel.thread_id)
        .where(SalesThreadModel.lead_id == lead_id, MessageModel.step == 0)
        .execution_options(populate_existing=True)
    )
    [message] = await session.scalars(query)
    assert message.sent_at is not None
    assert message.sent_at < at
    thread = await session.get(ThreadModel, message.thread_id)
    assert thread is not None
    assert message.next_action_at is not None, number
    assert message.internet_message_id is not None, number
    incoming = Incoming(
        message_id=f"<week-reply-{number}@firm{number}.example.test>",
        to=("sales@sender.example.test",),
        from_email=_email(number),
        subject=f"Re: {message.subject}",
        text=words,
        in_reply_to=message.internet_message_id,
    )
    accepted = await Inbox(session, now=at).accept(incoming)
    assert accepted.bound, (number, accepted.as_report)
    assert accepted.kind is ReplyKind.HUMAN
    assert accepted.to_sales is not None
    reply = await session.get(ReplyModel, accepted.to_sales)
    assert reply is not None
    assert (reply.thread_id, reply.message_id) == (thread.id, message.id)
    # PostgreSQL задаёт время вставки ответа по своим часам.
    reply.created_at = at
    await session.commit()
    await session.refresh(message)
    assert message.next_action_at is None, (number, message.next_action_at)
    queued: list[int] = []
    sales = SalesReplies(
        session,
        FakeClassifier(KindFound(kind, 0.95, quote=words)),
        hand_over=partial(handoff.start, enqueue=queued.append, now=lambda: at),
        verifier=FixtureVerifier,
        threshold=0.8,
        now=at,
    )
    handled = await sales.handle(reply.id)
    await session.commit()
    if number == 6:
        assert handled.route == "handoff"
        after = await sales.pass_on(handled)
        assert after.waits is False
        [row] = await session.scalars(select(SalesHandoffModel))
        assert (row.lead_id, row.thread_id) == (lead_id, thread.id)
        assert queued == [row.id]
        # Время вставки задаёт PostgreSQL, а часы сценария идут в марте 2027 года.
        row.created_at = at
        await session.commit()
    else:
        assert (handled.route, handled.waits) == ("agent", True)
        assert queued == []
    return queued


async def _responses(
    session: AsyncSession,
    ids: dict[str, int],
    http: httpx.AsyncClient,
    api: Recorder,
    alerts: Alerts,
) -> None:
    at = MONDAY + timedelta(hours=6)
    talk = SalesKind.WANTS_TO_TALK
    [job] = await _reply(session, ids[_email(6)], 6, talk, "Ring me on Thursday", at)
    crm = KommoFixture()
    result = await handoff.process(session, job, deps(http, alerts, crm, at=at))
    assert result["kommo"] == HandoffKommo.DONE.value
    assert result["telegram"] == HandoffTelegram.SENT.value
    assert len(crm.leads) == 1
    assert api.seen
    assert not alerts
    await _reply(session, ids[_email(7)], 7, SalesKind.QUESTION, "How much does it cost?", at)
    await _close_address(session, 8)
    assert await handoff.due(session, now=REPORT_AT) == []


async def _check_week(session: AsyncSession, first: int, second: int) -> None:
    week = weekly.Week.last_complete(REPORT_AT)
    assert week.start == MONDAY.date()
    query = (
        select(SalesLeadModel.email, MessageModel.step, MessageModel.sent_at)
        .select_from(MessageModel)
        .join(SalesThreadModel, SalesThreadModel.thread_id == MessageModel.thread_id)
        .join(SalesLeadModel, SalesLeadModel.id == SalesThreadModel.lead_id)
        .where(MessageModel.sent_at.is_not(None))
        .order_by(MessageModel.sent_at, MessageModel.id)
    )
    actual: dict[str, list[int]] = {_email(n): [] for n in NUMBERS}
    for email, step, sent_at in (await session.execute(query)).tuples():
        assert week.since <= sent_at < week.until
        actual[email].append(step)
    expected = {_email(n): [0, 1] for n in SILENT}
    expected.update({_email(n): [0] for n in (6, 7, 8)})
    expected.update({_email(n): [] for n in (4, 5)})
    for number in NUMBERS:
        email = _email(number)
        assert actual[email] == expected[email], (number, actual[email], expected[email])
    assert actual == expected
    report = await weekly.build(session, week, now=REPORT_AT)
    rows = {row.hypothesis_id: row.numbers for row in report.rows}
    a, b = rows[first], rows[second]
    assert (*a.steps[:2], a.answers, a.handed) == (5, 4, 1, 0)
    assert (*b.steps[:2], b.answers, b.handed) == (5, 3, 1, 1)
    assert (a.dialogs.waiting, b.dialogs.waiting) == (1, 0)
    assert a.replies[SalesKind.QUESTION.value] == 1
    assert b.replies[SalesKind.WANTS_TO_TALK.value] == 1
    assert [(lead.hypothesis_id, lead.email) for lead in report.leads] == [(second, _email(6))]
    assert report.total.steps[:2] == (10, 7)
    assert sum(report.total.steps) == report.expense.letters == 17
    assert (await weekly_counts.expense(session, week.period)).letters == 17


async def test_whole_week_by_lead_and_hypothesis(
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    http: httpx.AsyncClient,
    api: Recorder,
    alerts: Alerts,
) -> None:
    await session.connection()
    monkeypatch.setattr(socket, "getaddrinfo", replay._forbidden)
    monkeypatch.setattr(socket.socket, "connect", replay._forbidden)
    monkeypatch.setattr(socket.socket, "connect_ex", replay._forbidden)
    source = _transports()
    world = await w.world(session, monkeypatch)
    _week_settings(monkeypatch, world)
    first = world.hypothesis_id
    second, ids = await _week_queue(session, first)
    for minute in range(0, 360, 15):
        at = MONDAY + timedelta(minutes=minute)
        result = await autosend.run(session, source, now=at)
        assert result.unsure is None, (at, result.details)
    assert Counter(item.to for item in _seen(source)) == Counter(_email(n) for n in FIRSTS)
    await _responses(session, ids, http, api, alerts)
    later = 0
    for day in range(1, 7):
        for minute in range(0, 420, 20):
            at = MONDAY + timedelta(days=day, minutes=minute)
            result = await autosend.run(session, source, now=at)
            assert not result.sent, (at, result.details)
            assert result.unsure is None
            report = await followups.send_due(session, transport=source, limit=12, now=at)
            assert report.unknown == 0, (at, report)
            later += report.sent
    await _check_week(session, first, second)
    expected = Counter(_email(n) for n in (*FIRSTS, *SILENT))
    assert Counter(item.to for item in _seen(source)) == expected
    assert later == 7
