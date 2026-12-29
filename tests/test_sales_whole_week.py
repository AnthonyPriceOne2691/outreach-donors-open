"""№2900. Двенадцать синтетических лидов от общего списка до очереди.

Сайты 1 и 2 рассматриваются в обоих сегментах. При смене цены во время
работы модели прежнее письмо блокируется и обновляется на том же месте.
Продолжение недельного сценария начинается с двенадцати готовых писем.
"""

from __future__ import annotations

import socket
from dataclasses import replace
from datetime import timedelta

import httpx
import pytest
from backend.features.core.domain import MessageStatus
from backend.features.core.models.outreach import MessageModel
from backend.features.letters.compose import Rendered
from backend.features.letters.rewrite import Personalization, RewriteResult
from backend.features.letters.sending import NotReadyError
from backend.features.sales import (
    autobuild,
    autosend_window,
    clean_write,
    handoff,
    hypotheses,
    intake,
    mail,
    queue,
    segment_judge,
)
from backend.features.sales.hypothesis_countries import CountryPolicy
from backend.features.sales.kommo import KommoFixture
from backend.features.sales.models import LeadStatus, SalesLeadModel, SalesThreadModel
from backend.features.sales.segment_facts import Place
from backend.features.sales.segment_models import Lane
from backend.features.sales.segment_scope import Scope
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from tests import test_sales_resume_replay as replay
from tests import test_sales_send_world as w
from tests.test_sales_handoff import Alerts, alerts, api, deps, http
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
