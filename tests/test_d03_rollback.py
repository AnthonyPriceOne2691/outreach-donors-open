"""Д03. Потеря подтверждения, повторы задачи и откат на независимых соединениях PostgreSQL."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from backend.api.replies import lead_kommo_api
from backend.config import outreach, reply_kind
from backend.features.core.domain import AuditAction
from backend.features.core.models.access import AuditLogModel
from backend.features.core.models.lead_kommo import LeadKommoModel
from backend.features.core.models.outreach import ReplyModel
from backend.features.lead_kommo import handoff, jobs
from backend.features.replies import lead_park, reply_kind_pass
from backend.features.replies.advertiser_reply import Kind
from backend.features.replies.lead_decision import MODEL_BY
from backend.features.replies.pipeline import Inbox
from backend.features.sales.kommo_types import (
    CreatedLead,
    KommoUnavailableError,
    KommoUnconfirmedError,
    NewLead,
)
from backend.workers import reply_kind_jobs
from sqlalchemy import Engine, event, func, select
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import Session
from tests.committed_db import committed_sessions
from tests.test_lead_auto_price import NOW, PRICE, _event, _reader

CREATED = CreatedLead(id=701, url="", contact_id=None, company_id=None, contact_found=False)


class _CommitError(RuntimeError):
    """Управляемая авария перед фиксацией транзакции."""


@dataclass
class _Case:
    factory: async_sessionmaker[AsyncSession]
    database: AsyncEngine
    reply_id: int
    queued: list[int]
    gateway: Mock
    alert: AsyncMock
    clients: list[httpx.AsyncClient]

    async def hand(self) -> int:
        async with self.factory() as session:
            client = _reader(Kind.PRICE_QUESTION, PRICE)
            passed = await reply_kind_pass.run(session, client, now=NOW, limit=1)
            assert (passed.read, passed.handed, passed.parked) == (1, 1, 0)
            row = (await session.scalars(select(LeadKommoModel))).one()
            assert row.reply_id == self.reply_id
            assert row.started_by == MODEL_BY
            _pending(row)
            assert self.queued == [row.id]
            return row.id


def _pending(row: LeadKommoModel) -> None:
    assert row.state == handoff.State.PENDING.value
    assert row.attempts == 0
    assert row.claimed_at is None
    assert row.due_at is not None
    assert row.done_at is None
    assert row.kommo_lead_id is None
    assert row.last_error is None


@pytest.fixture
async def case(monkeypatch: pytest.MonkeyPatch, engine: AsyncEngine) -> AsyncIterator[_Case]:
    monkeypatch.setattr(reply_kind, "LEAD_KOMMO_AUTO", True)
    monkeypatch.setattr(outreach, "LEAD_KOMMO_TAG", "priceguard")
    monkeypatch.setattr(outreach, "LEAD_WEBHOOK_URL", "")
    queued: list[int] = []
    clients: list[httpx.AsyncClient] = []
    gateway = Mock()
    gateway.create_complex_lead = AsyncMock(return_value=CREATED)
    alert = AsyncMock(return_value=True)
    unexpected = Mock(side_effect=AssertionError("Обращение к HTTP запрещено"))

    def isolated_http() -> httpx.AsyncClient:
        client = httpx.AsyncClient(transport=httpx.MockTransport(unexpected))
        clients.append(client)
        return client

    monkeypatch.setattr(jobs, "queue", queued.append)
    monkeypatch.setattr(jobs, "_http", isolated_http)
    monkeypatch.setattr(jobs, "lead_client", lambda _http: gateway)
    monkeypatch.setattr(jobs, "send_alert", alert)
    async with committed_sessions() as factory:
        async with factory() as seed:
            database = seed.bind
            assert isinstance(database, AsyncEngine)
            incoming = await _event(seed, PRICE)
            accepted = await Inbox(seed, now=NOW).accept(incoming)
            assert accepted.bound
            assert accepted.reply_id is not None
            reply_id = accepted.reply_id
            await seed.commit()
        url = database.url
        monkeypatch.setattr(jobs, "create_async_engine", lambda _dsn: create_async_engine(url))
        yield _Case(factory, database, reply_id, queued, gateway, alert, clients)
        unexpected.assert_not_called()
        assert all(client.is_closed for client in clients)
    async with AsyncSession(engine) as check:
        assert await check.get(ReplyModel, reply_id) is None
        assert await check.scalar(select(LeadKommoModel.id)) is None


def _assert_attempt_alarm(row: LeadKommoModel, attempt: int) -> str:
    assert row.state == handoff.State.UNCONFIRMED.value
    assert row.attempts == attempt
    text = row.last_error
    assert text is not None
    assert f"диалога №{row.thread_id}" in text
    assert f"попытка №{attempt}" in text
    assert "автоповтора нет" in text
    concern = handoff.REFUSALS[handoff.State.UNCONFIRMED]
    assert concern.cause
    assert concern.todo in text
    assert text.splitlines()[-1] == concern.words
    assert text.count(concern.words) == 1
    assert PRICE not in text
    assert "advertiser.test" not in text
    return text


async def _blocked(case: _Case, row_id: int) -> None:
    later = datetime.now(UTC) + timedelta(days=1)
    async with case.factory() as fresh:
        row = (await fresh.scalars(select(LeadKommoModel))).one()
        assert (row.id, row.reply_id) == (row_id, case.reply_id)
        alarm = _assert_attempt_alarm(row, 1)
        assert row.state == handoff.State.UNCONFIRMED.value
        assert row.attempts == 1
        assert row.due_at is None
        assert row.done_at is None
        assert row.kommo_lead_id is None
        assert not handoff.again(row, now=later)
        reply = await fresh.get(ReplyModel, case.reply_id)
        assert reply is not None
        sent = await lead_kommo_api.send_again(fresh, reply, by="оператор")
        assert not sent.moved
        assert sent.code == handoff.State.UNCONFIRMED.value
        assert row_id not in await handoff.due(fresh, now=later)
    assert await jobs.retry_pass(now=later) == []
    repeated = await jobs.run(row_id)
    assert repeated["state"] == handoff.State.UNCONFIRMED.value
    assert repeated["kommo_lead_id"] is None
    assert case.queued == [row_id]
    case.gateway.create_complex_lead.assert_awaited_once()
    async with case.factory() as check:
        stored = (await check.scalars(select(LeadKommoModel))).one()
        assert stored.id == row_id
        assert stored.state == handoff.State.UNCONFIRMED.value
        assert stored.attempts == 1
        assert stored.kommo_lead_id is None
        assert stored.due_at is None
        assert stored.last_error == alarm


async def test_d03_stop_after_intent_before_gateway(
    case: _Case, monkeypatch: pytest.MonkeyPatch
) -> None:
    row_id = await case.hand()
    async with case.factory() as worker:
        commit = worker.commit

        async def stop_after_commit() -> None:
            await commit()
            raise asyncio.CancelledError

        with monkeypatch.context() as patch:
            patch.setattr(worker, "commit", stop_after_commit)
            with pytest.raises(asyncio.CancelledError):
                await handoff.process(worker, row_id, case.gateway, case.alert, now=NOW)
        assert not worker.in_transaction()
    case.gateway.create_complex_lead.assert_not_awaited()
    async with case.factory() as observer:
        row = await observer.get(LeadKommoModel, row_id)
        assert row is not None
        assert row.claimed_at == NOW
        assert row.due_at is None
        alarm = _assert_attempt_alarm(row, 1)
        assert handoff.said(row) == alarm
    assert (await jobs.run(row_id))["state"] == handoff.State.UNCONFIRMED.value
    later = NOW + timedelta(seconds=handoff.sales_cfg.HANDOFF_CLAIM_SEC + 1)
    assert await jobs.retry_pass(now=later) == []
    async with case.factory() as check:
        saved = await check.get(LeadKommoModel, row_id)
        assert saved is not None
        assert _assert_attempt_alarm(saved, 1) == alarm
    assert case.queued == [row_id]
    case.gateway.create_complex_lead.assert_not_awaited()
    case.alert.assert_not_awaited()


async def test_d03_stop_while_awaiting_gateway_preserves_alarm(case: _Case) -> None:
    row_id = await case.hand()
    observed: list[str] = []

    async def interrupt(lead: NewLead) -> CreatedLead:
        async with case.factory() as observer:
            row = await observer.get(LeadKommoModel, row_id, with_for_update={"nowait": True})
            assert row is not None
            assert row.claimed_at is not None
            assert row.due_at is None
            assert row.kommo_lead_id is None
            alarm = _assert_attempt_alarm(row, 1)
            assert lead.email not in alarm
            assert handoff.said(row) == alarm
            observed.append(alarm)
        case.alert.assert_not_awaited()
        raise asyncio.CancelledError

    case.gateway.create_complex_lead.side_effect = interrupt
    with pytest.raises(asyncio.CancelledError):
        await jobs.run(row_id)
    await _blocked(case, row_id)
    async with case.factory() as check:
        saved = await check.get(LeadKommoModel, row_id)
        assert saved is not None
        assert observed == [_assert_attempt_alarm(saved, 1)]
    case.alert.assert_not_awaited()


async def test_d03_lost_ack_blocks_concurrent_and_late_replay(case: _Case) -> None:
    row_id = await case.hand()
    entered = asyncio.Event()
    release = asyncio.Event()

    async def lose_answer(lead: NewLead) -> CreatedLead:
        assert lead.site == "advertiser.test"
        assert PRICE in lead.note
        assert case.gateway.create_complex_lead.await_count == 1
        entered.set()
        await release.wait()
        raise KommoUnconfirmedError("Ответ шлюза потерян")

    case.gateway.create_complex_lead.side_effect = lose_answer
    async with case.factory() as other:
        stale = await other.get(LeadKommoModel, row_id)
        assert stale is not None
        _pending(stale)
        async with asyncio.timeout(15), asyncio.TaskGroup() as tasks:
            first = tasks.create_task(jobs.run(row_id))
            try:
                await entered.wait()
                assert not first.done()
                reply = await other.get(ReplyModel, case.reply_id)
                assert reply is not None
                sent = await lead_kommo_api.send_again(other, reply, by="оператор")
                assert not sent.moved
                assert sent.code == handoff.State.UNCONFIRMED.value
                assert stale.attempts == 1
                assert stale.claimed_at is not None
                assert stale.due_at is None
                _assert_attempt_alarm(stale, 1)
                case.alert.assert_not_awaited()
                duplicate = await jobs.run(row_id)
                assert duplicate["state"] == handoff.State.UNCONFIRMED.value
                assert not first.done()
                assert case.queued == [row_id]
                case.gateway.create_complex_lead.assert_awaited_once()
            finally:
                release.set()
        assert first.result()["state"] == handoff.State.UNCONFIRMED.value
    async with case.factory() as fresh:
        saved = await fresh.get(LeadKommoModel, row_id)
        assert saved is not None
        assert saved.claimed_at is None
        assert saved.last_error is not None
        assert "Ответ шлюза потерян" in _assert_attempt_alarm(saved, 1)
        assert "Ответ шлюза потерян" not in handoff.said(saved)
    await _blocked(case, row_id)
    case.alert.assert_awaited_once()


@pytest.mark.parametrize("after_send", [False, True], ids=["before-intent", "after-send"])
async def test_d03_worker_rollback(
    case: _Case, monkeypatch: pytest.MonkeyPatch, *, after_send: bool
) -> None:
    row_id = await case.hand()
    failure = _CommitError("Авария фиксации")
    worker_engine = create_async_engine(case.database.url)
    worker = AsyncSession(worker_engine, expire_on_commit=False)
    commit = worker.commit
    disposed: list[Engine] = []
    listener = disposed.append
    event.listen(worker_engine.sync_engine, "engine_disposed", listener)
    query = select(LeadKommoModel).where(LeadKommoModel.id == row_id)
    async with case.factory() as observer:
        observer_pid = await observer.scalar(select(func.pg_backend_pid()))
        original = (await observer.scalars(query)).one()
        _pending(original)
        due_at = original.due_at

        async def fail_commit() -> None:
            if after_send and case.gateway.create_complex_lead.await_count == 0:
                await commit()
                return
            if not after_send:
                assert await observer.scalar(query.with_for_update(skip_locked=True)) is None
            await worker.flush()
            worker_pid = await worker.scalar(select(func.pg_backend_pid()))
            assert isinstance(worker_pid, int)
            assert isinstance(observer_pid, int)
            assert worker_pid != observer_pid
            pending = (await worker.scalars(query.execution_options(populate_existing=True))).one()
            await observer.refresh(original)
            if after_send:
                case.gateway.create_complex_lead.assert_awaited_once()
                assert pending.state == handoff.State.DONE.value
                assert pending.kommo_lead_id == CREATED.id
                assert pending.last_error is None
                _assert_attempt_alarm(original, 1)
                assert original.state == handoff.State.UNCONFIRMED.value
                assert original.attempts == 1
                assert original.kommo_lead_id is None
            else:
                case.gateway.create_complex_lead.assert_not_awaited()
                assert pending.state == handoff.State.UNCONFIRMED.value
                assert pending.attempts == 1
                assert pending.claimed_at is not None
                assert pending.due_at is None
                _assert_attempt_alarm(pending, 1)
                _pending(original)
            raise failure

        try:
            with monkeypatch.context() as patch:
                patch.setattr(worker, "commit", fail_commit)
                patch.setattr(jobs, "create_async_engine", lambda _dsn: worker_engine)
                patch.setattr(jobs, "async_sessionmaker", lambda _engine, **_kw: lambda: worker)
                with pytest.raises(_CommitError) as caught:
                    await jobs.run(row_id)
                assert caught.value is failure
            assert not worker.in_transaction()
            assert disposed == [worker_engine.sync_engine]
            assert len(case.clients) == 1
            assert case.clients[0].is_closed
            case.alert.assert_not_awaited()
            unlocked = query.with_for_update(nowait=True).execution_options(populate_existing=True)
            restored = (await observer.scalars(unlocked)).one()
            assert restored.id == row_id
            if after_send:
                assert restored.state == handoff.State.UNCONFIRMED.value
                assert restored.attempts == 1
                assert restored.kommo_lead_id is None
                _assert_attempt_alarm(restored, 1)
            else:
                _pending(restored)
                assert restored.due_at == due_at
        finally:
            event.remove(worker_engine.sync_engine, "engine_disposed", listener)
            await worker.close()
            if not disposed:
                await worker_engine.dispose()
    if after_send:
        await _blocked(case, row_id)
    else:
        async with case.factory() as fresh:
            saved = (await fresh.scalars(select(LeadKommoModel))).one()
            assert saved.id == row_id
            _pending(saved)
            assert saved.due_at == due_at
        case.gateway.create_complex_lead.assert_not_awaited()
        assert (await jobs.run(row_id))["state"] == handoff.State.DONE.value
        assert (await jobs.run(row_id))["kommo_lead_id"] == CREATED.id
        case.gateway.create_complex_lead.assert_awaited_once()
        assert case.queued == [row_id]
        async with case.factory() as check:
            done = await check.get(LeadKommoModel, row_id)
            assert done is not None
            assert done.state == handoff.State.DONE.value
            assert done.kommo_lead_id == CREATED.id
            assert done.last_error is None
        case.alert.assert_not_awaited()


async def test_d03_known_non_delivery_can_retry(case: _Case) -> None:
    row_id = await case.hand()
    case.gateway.create_complex_lead.side_effect = [
        KommoUnavailableError("Соединение не установлено"),
        CREATED,
    ]
    first = await jobs.run(row_id)
    assert first["state"] == handoff.State.RETRY.value
    async with case.factory() as fresh:
        row = (await fresh.scalars(select(LeadKommoModel))).one()
        assert row.attempts == 1
        assert row.claimed_at is None
        assert row.due_at is not None
        assert await handoff.due(fresh, now=row.due_at) == [row_id]
    case.alert.assert_awaited_once()
    assert (await jobs.run(row_id))["state"] == handoff.State.DONE.value
    assert case.alert.await_count == 2
    assert (await jobs.run(row_id))["kommo_lead_id"] == CREATED.id
    assert case.gateway.create_complex_lead.await_count == 2
    messages = [call.args[0].splitlines() for call in case.alert.await_args_list]
    assert [lines[-1] for lines in messages] == [
        handoff.REFUSALS[handoff.State.RETRY].words,
        handoff.RECOVERED.words,
    ]
    for lines in messages:
        assert lines.count(lines[-1]) == 1
    async with case.factory() as check:
        saved = (await check.scalars(select(LeadKommoModel))).one()
        assert saved.attempts == 2
        assert saved.kommo_lead_id == CREATED.id
        assert saved.due_at is None
        assert saved.last_error is None


async def test_d03_second_lost_ack_survives_rollback_and_restart(case: _Case) -> None:
    row_id = await case.hand()
    gateway = case.gateway.create_complex_lead
    gateway.side_effect = [
        KommoUnavailableError("Соединение не установлено"),
        KommoUnconfirmedError("Ответ второй попытки потерян"),
    ]
    first = await jobs.run(row_id)
    assert first["state"] == handoff.State.RETRY.value
    gateway.assert_awaited_once()
    case.alert.assert_awaited_once()
    async with case.factory() as fresh:
        row = (await fresh.scalars(select(LeadKommoModel))).one()
        assert row.id == row_id
        assert row.attempts == 1
        assert row.claimed_at is None
        assert row.due_at is not None
        retry_at = row.due_at
    assert await jobs.retry_pass(now=retry_at) == [row_id]
    assert case.queued == [row_id, row_id]

    failure = _CommitError("Авария фиксации второго результата")
    async with case.factory() as worker, case.factory() as observer:
        observer_pid = await observer.scalar(select(func.pg_backend_pid()))
        assert isinstance(observer_pid, int)

        def interrupt(db: Session) -> None:
            if gateway.await_count == 1:
                return
            assert gateway.await_count == 2
            db.flush()
            assert db.scalar(select(func.pg_backend_pid())) != observer_pid
            pending = db.get(LeadKommoModel, row_id, populate_existing=True)
            assert pending is not None
            assert pending.state == handoff.State.UNCONFIRMED.value
            assert pending.attempts == 2
            assert pending.claimed_at is None
            assert pending.last_error is not None
            assert "Ответ второй попытки потерян" in pending.last_error
            _assert_attempt_alarm(pending, 2)
            raise failure

        event.listen(worker.sync_session, "before_commit", interrupt)
        try:
            with pytest.raises(_CommitError) as caught:
                await handoff.process(worker, row_id, case.gateway, case.alert, now=retry_at)
            assert caught.value is failure
        finally:
            event.remove(worker.sync_session, "before_commit", interrupt)
        assert not worker.in_transaction()
        saved = await observer.get(LeadKommoModel, row_id, with_for_update={"nowait": True})
        assert saved is not None
        assert saved.state == handoff.State.UNCONFIRMED.value
        assert saved.attempts == 2
        assert saved.claimed_at == retry_at
        alarm = _assert_attempt_alarm(saved, 2)
        assert "Ответ второй попытки потерян" not in alarm
        assert saved.due_at is None
        assert saved.done_at is None
        assert saved.kommo_lead_id is None
    assert gateway.await_count == 2
    case.alert.assert_awaited_once()

    restarted = await jobs.run(row_id)
    assert restarted["state"] == handoff.State.UNCONFIRMED.value
    assert restarted["kommo_lead_id"] is None
    later = retry_at + timedelta(seconds=handoff.sales_cfg.HANDOFF_CLAIM_SEC + 1)
    assert await jobs.retry_pass(now=later) == []
    async with case.factory() as fresh:
        reply = await fresh.get(ReplyModel, case.reply_id)
        assert reply is not None
        sent = await lead_kommo_api.send_again(fresh, reply, by="оператор")
        assert not sent.moved
        assert sent.code == handoff.State.UNCONFIRMED.value
        assert await handoff.due(fresh, now=later) == []
        replay = await handoff.process(fresh, row_id, case.gateway, case.alert, now=later)
        assert replay["state"] == handoff.State.UNCONFIRMED.value
    async with case.factory() as check:
        stored = (await check.scalars(select(LeadKommoModel))).one()
        assert (stored.id, stored.reply_id) == (row_id, case.reply_id)
        assert stored.attempts == 2
        assert stored.state == handoff.State.UNCONFIRMED.value
        assert _assert_attempt_alarm(stored, 2) == alarm
        assert stored.due_at is None
        assert stored.done_at is None
        assert stored.kommo_lead_id is None
    assert case.queued == [row_id, row_id]
    assert gateway.await_count == 2
    case.alert.assert_awaited_once()


async def _waiting(session: AsyncSession, reply_id: int) -> None:
    reply = (await session.scalars(reply_kind_pass.waiting())).one()
    assert reply.id == reply_id
    assert reply.thread_id is not None
    assert reply.reviewed_at is None
    assert reply.reviewed_by is None
    assert reply.model_parse is None
    assert reply.decision is None
    assert await session.scalar(select(LeadKommoModel.id)) is None
    assert await lead_park.had(session, reply.thread_id) == set()
    taken = select(func.count()).where(AuditLogModel.action == AuditAction.LEAD_TAKEN)
    assert await session.scalar(taken) == 0


async def test_d03_client_setup_failure_restores_context(
    case: _Case, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = reply_kind_jobs.ReplyKindClient
    enabled = reply_kind.ENABLED
    failure = RuntimeError("Авария подготовки клиента модели")
    build = Mock(side_effect=failure)
    with monkeypatch.context() as patch:
        patch.setattr(reply_kind, "ENABLED", True)
        patch.setattr(reply_kind_jobs, "ReplyKindClient", build)
        patch.setattr(reply_kind_jobs, "create_async_engine", jobs.create_async_engine)
        with pytest.raises(RuntimeError, match="Авария подготовки клиента") as caught:
            await reply_kind_jobs.run_pass()
        assert caught.value is failure
    build.assert_called_once_with()
    assert reply_kind_jobs.ReplyKindClient is original
    assert reply_kind.ENABLED is enabled
    async with case.factory() as fresh:
        await _waiting(fresh, case.reply_id)
    assert case.queued == []
    assert case.clients == []
    case.alert.assert_not_awaited()
    case.gateway.create_complex_lead.assert_not_awaited()


async def _interrupt_nested(writer: AsyncSession, reply_id: int, failure: _CommitError) -> None:
    client = _reader(Kind.PRICE_QUESTION, PRICE)

    def interrupt(db: Session) -> None:
        assert db.in_nested_transaction()
        db.flush()
        changed = db.get(ReplyModel, reply_id, populate_existing=True)
        assert changed is not None
        assert changed.reviewed_by == MODEL_BY
        assert changed.model_parse is not None
        assert changed.model_parse["handed"] is True
        row = db.scalars(select(LeadKommoModel)).one()
        assert row.reply_id == reply_id
        _pending(row)
        taken = select(func.count()).where(AuditLogModel.action == AuditAction.LEAD_TAKEN)
        assert db.scalar(taken) == 1
        raise failure

    async with writer.begin_nested():
        event.listen(writer.sync_session, "before_commit", interrupt)
        try:
            await reply_kind_pass.run(writer, client, now=NOW, limit=1)
        finally:
            event.remove(writer.sync_session, "before_commit", interrupt)


async def test_d03_nested_rollback_preserves_outer_change(case: _Case) -> None:
    failure = _CommitError("Откат вложенной передачи")
    control = "D03 saved change"
    async with case.factory() as writer, case.factory() as observer:
        async with writer.begin() as outer:
            writer_pid = await writer.scalar(select(func.pg_backend_pid()))
            observer_pid = await observer.scalar(select(func.pg_backend_pid()))
            assert isinstance(writer_pid, int)
            assert isinstance(observer_pid, int)
            assert writer_pid != observer_pid
            reply = await writer.get(ReplyModel, case.reply_id)
            assert reply is not None
            previous = reply.from_name
            assert previous != control
            reply.from_name = control
            await writer.flush()
            with pytest.raises(_CommitError) as caught:
                await _interrupt_nested(writer, case.reply_id, failure)
            assert caught.value is failure
            assert outer.is_active
            assert not writer.in_nested_transaction()
            await _waiting(writer, case.reply_id)
            await _waiting(observer, case.reply_id)
            query = select(ReplyModel.from_name).where(ReplyModel.id == case.reply_id)
            assert await writer.scalar(query) == control
            assert await observer.scalar(query) == previous
        assert await observer.scalar(query) == control
    async with case.factory() as fresh:
        await _waiting(fresh, case.reply_id)
        assert await fresh.scalar(query) == control
        assert await fresh.scalar(select(func.count()).select_from(ReplyModel)) == 1
    assert case.queued == []
    assert case.clients == []
    case.gateway.create_complex_lead.assert_not_awaited()
    case.alert.assert_not_awaited()
