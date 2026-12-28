"""Д03. Границы автопередачи и повторов на синтетических данных."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock, Mock

import pytest
from backend.features.core.models.lead_kommo import LeadKommoModel
from backend.features.core.models.outreach import ReplyModel
from backend.features.lead_kommo import handoff, jobs
from backend.features.replies import lead_auto, reply_kind_pass
from backend.features.replies.advertiser_reply import Kind, Read
from backend.features.sales.kommo_types import CreatedLead, NewLead
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy import select
from tests import test_d03_rollback as rollback
from tests.test_lead_auto_price import NOW, PRICE, _reader

# Та же изоляция очереди, шлюза и независимых соединений, что в проверках отката Д03.
edge = rollback.case


async def test_d03_late_success_after_claim_expiry(edge: rollback._Case) -> None:
    """Поломка — истечение захвата запускает вторую сделку или теряет поздний успех первой."""
    row_id = await edge.hand()
    later = NOW + timedelta(seconds=handoff.sales_cfg.HANDOFF_CLAIM_SEC + 1)
    entered = asyncio.Event()
    release = asyncio.Event()

    async def delayed(lead: NewLead) -> CreatedLead:
        assert PRICE in lead.note
        assert edge.gateway.create_complex_lead.await_count == 1
        entered.set()
        await release.wait()
        return rollback.CREATED

    edge.gateway.create_complex_lead.side_effect = delayed
    async with edge.factory() as worker, edge.factory() as other:
        async with asyncio.timeout(15), asyncio.TaskGroup() as tasks:
            first = tasks.create_task(
                handoff.process(worker, row_id, edge.gateway, edge.alert, now=NOW)
            )
            try:
                await entered.wait()
                assert not worker.in_transaction()
                assert await handoff.due(other, now=later) == []
                repeat = await handoff.process(other, row_id, edge.gateway, edge.alert, now=later)
                assert repeat["state"] == handoff.State.UNCONFIRMED.value
                assert repeat["kommo_lead_id"] is None
                assert not first.done()
                edge.gateway.create_complex_lead.assert_awaited_once()
            finally:
                release.set()
        assert first.result()["state"] == handoff.State.DONE.value
        assert first.result()["kommo_lead_id"] == rollback.CREATED.id
    async with edge.factory() as fresh:
        row = (await fresh.scalars(select(LeadKommoModel))).one()
        assert row.id == row_id
        assert row.state == handoff.State.DONE.value
        assert row.kommo_lead_id == rollback.CREATED.id
        assert row.attempts == 1
        assert row.done_at is not None
        assert row.claimed_at is None
        assert row.last_error is None
        assert row.due_at is None
        assert not handoff.again(row, now=later)
    assert (await jobs.run(row_id))["kommo_lead_id"] == rollback.CREATED.id
    edge.gateway.create_complex_lead.assert_awaited_once()
    edge.alert.assert_not_awaited()
    assert edge.queued == [row_id]


async def test_d03_double_start_keeps_first_row(edge: rollback._Case) -> None:
    """Поломка — два одновременных старта создают дубль или перезаписывают автора первого."""
    ready = asyncio.Barrier(2)

    async def start(author: str) -> tuple[int, str]:
        async with edge.factory() as session:
            reply = await session.get(ReplyModel, edge.reply_id)
            assert reply is not None
            await ready.wait()
            row = await handoff.start(session, reply, by=author, now=NOW)
            assert row is not None
            rollback._pending(row)
            result = row.id, row.started_by
            await session.commit()
            return result

    async with asyncio.timeout(15), asyncio.TaskGroup() as tasks:
        first = tasks.create_task(start("first"))
        second = tasks.create_task(start("second"))
    assert first.result() == second.result()
    row_id, author = first.result()
    assert author in {"first", "second"}
    async with edge.factory() as fresh:
        saved = (await fresh.scalars(select(LeadKommoModel))).one()
        assert (saved.id, saved.started_by) == (row_id, author)
        assert saved.reply_id == edge.reply_id
        rollback._pending(saved)
    assert edge.queued == []
    edge.gateway.create_complex_lead.assert_not_awaited()


async def test_d03_redis_failure_requeues_at_next_deadline(
    edge: rollback._Case, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Поломка — сбой Redis засчитывается как постановка или навсегда теряет строку."""
    row_id = await edge.hand()
    async with edge.factory() as session:
        row = await session.get(LeadKommoModel, row_id)
        assert row is not None
        assert row.due_at is not None
        deadline = row.due_at
    unavailable = Mock(side_effect=RedisConnectionError("очередь недоступна"))
    with monkeypatch.context() as patch:
        patch.setattr(jobs, "queue", unavailable)
        assert await jobs.retry_pass(now=deadline) == []
        unavailable.assert_called_once_with(row_id)
    next_due = deadline + timedelta(seconds=handoff.sales_cfg.HANDOFF_RETRY_SEC)
    async with edge.factory() as fresh:
        saved = (await fresh.scalars(select(LeadKommoModel))).one()
        rollback._pending(saved)
        assert saved.id == row_id
        assert saved.due_at == next_due
    assert await jobs.retry_pass(now=next_due - timedelta(microseconds=1)) == []
    assert edge.queued == [row_id]
    assert await jobs.retry_pass(now=next_due) == [row_id]
    assert await jobs.retry_pass(now=next_due) == []
    assert edge.queued == [row_id, row_id]
    edge.gateway.create_complex_lead.assert_not_awaited()


async def test_d03_cancel_running_job_keeps_attempt(edge: rollback._Case) -> None:
    """Поломка — отмена задачи проглатывается или разрешает повтор неизвестной отправки."""
    row_id = await edge.hand()
    entered = asyncio.Event()
    release = asyncio.Event()

    async def pending(lead: NewLead) -> CreatedLead:
        assert lead.site == "advertiser.test"
        entered.set()
        await release.wait()
        return rollback.CREATED

    edge.gateway.create_complex_lead.side_effect = pending
    async with asyncio.timeout(15), asyncio.TaskGroup() as tasks:
        worker = tasks.create_task(jobs.run(row_id))
        try:
            await entered.wait()
            assert worker.cancel()
            with pytest.raises(asyncio.CancelledError):
                await worker
        finally:
            release.set()
    assert worker.cancelled()
    assert len(edge.clients) == 1
    assert edge.clients[0].is_closed
    await rollback._blocked(edge, row_id)
    edge.alert.assert_not_awaited()


def test_d03_fractional_rate_before_question() -> None:
    """Поломка — первая запятая дробной цены ошибочно разделяет тариф и вопрос."""
    rate = "Our price is 125,50 EUR"
    read = Read(kind=Kind.THEIR_PRICE, quote=rate, confidence=1.0)
    assert lead_auto.leads(read, text=rate)
    assert lead_auto.leads(read, text=f"{rate}, what is your price?")
    assert not lead_auto.leads(read, text=f"{rate}, when is the deadline?")
    assert not lead_auto.leads(read, text="Our price is 125,05 EUR, what is your price?")


def test_d03_unsubscribe_outside_price_quote_blocks_handoff() -> None:
    """Поломка — проверка одной цитаты пропускает отписку в остальном тексте автора."""
    question = "What is your price?"
    read = Read(kind=Kind.PRICE_QUESTION, quote=question, confidence=1.0)
    assert lead_auto.leads(read, text=question)
    assert not lead_auto.leads(read, text=f"{question}\n\nPlease UNSUBSCRIBE me.")
    assert not lead_auto.leads(read, text=f"Отпишите меня. {question}")


async def test_d03_html_quote_cannot_create_lead(edge: rollback._Case) -> None:
    """Поломка — чужой вопрос из HTML-цитаты принимается за слова отправителя."""
    own = "I have forwarded the message to my colleague."
    question = "What is your price?"
    html = f"<html><body><p>{own}</p><blockquote><p>{question}</p></blockquote></body></html>"
    read = Read(kind=Kind.PRICE_QUESTION, quote=question, confidence=1.0)
    assert lead_auto.leads(read, text=question)
    client = Mock()
    client.read = AsyncMock(return_value=read)
    async with edge.factory() as session:
        reply = await session.get(ReplyModel, edge.reply_id)
        assert reply is not None
        reply.raw_body = html
        await session.commit()
        passed = await reply_kind_pass.run(session, client, now=NOW, limit=1)
        assert (passed.read, passed.handed, passed.parked, passed.refused) == (1, 0, 0, 0)
    client.read.assert_awaited_once()
    assert client.read.await_args.args[0] == own
    async with edge.factory() as fresh:
        saved = await fresh.get(ReplyModel, edge.reply_id)
        assert saved is not None
        assert saved.model_parse is not None
        assert saved.model_parse["handed"] is False
        assert saved.reviewed_at is None
        assert saved.decision is None
        assert await fresh.scalar(select(LeadKommoModel.id)) is None
    assert edge.queued == []
    edge.gateway.create_complex_lead.assert_not_awaited()


async def test_d03_reply_commit_failure_rolls_back_before_queue(
    edge: rollback._Case, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Поломка — задача ставится до коммита или после отката остаётся частичное решение."""
    client = _reader(Kind.PRICE_QUESTION, PRICE)
    failure = RuntimeError("сбой фиксации снимка")
    async with edge.factory() as writer, edge.factory() as observer:

        async def fail_commit() -> None:
            await writer.flush()
            changed = await writer.get(ReplyModel, edge.reply_id, populate_existing=True)
            assert changed is not None
            assert changed.model_parse is not None
            assert changed.model_parse["handed"] is True
            row = (await writer.scalars(select(LeadKommoModel))).one()
            assert row.reply_id == edge.reply_id
            rollback._pending(row)
            assert edge.queued == []
            await rollback._waiting(observer, edge.reply_id)
            raise failure

        with monkeypatch.context() as patch:
            patch.setattr(writer, "commit", fail_commit)
            with pytest.raises(RuntimeError, match="сбой фиксации снимка") as caught:
                await reply_kind_pass.run(writer, client, now=NOW, limit=1)
            assert caught.value is failure
        await writer.rollback()
        assert not writer.in_transaction()
        await rollback._waiting(writer, edge.reply_id)
    async with edge.factory() as fresh:
        await rollback._waiting(fresh, edge.reply_id)
    assert edge.queued == []
    edge.gateway.create_complex_lead.assert_not_awaited()
    row_id = await edge.hand()
    assert edge.queued == [row_id]
