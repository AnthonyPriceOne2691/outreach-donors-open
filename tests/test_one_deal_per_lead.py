"""Строка 52. Одна передача лида на независимых соединениях стенда Д03."""

from __future__ import annotations

import asyncio
import logging
import runpy
import sys
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from backend.api.replies import lead_kommo_api, routes
from backend.api.threads import routes as threads
from backend.features.core.domain import ReplyKind, Stage
from backend.features.core.models.access import UserModel
from backend.features.core.models.lead_kommo import LeadKommoModel
from backend.features.core.models.outreach import CampaignModel, ReplyModel, ThreadModel
from backend.features.lead_kommo import handoff, jobs
from backend.features.lead_kommo.jobs import lead_client as real_lead_client
from backend.features.replies import lead_auto
from backend.features.replies.advertiser_reply import Kind, Read
from backend.features.replies.lead_decision import MODEL_BY
from backend.features.replies.repository import LeadError, ReplyRepository
from backend.shared import logs
from sqlalchemy import select
from sqlalchemy.ext import asyncio as sqlalchemy_asyncio
from tests import test_d03_rollback as rollback
from tests import test_sales_kommo_gateway as gateway
from tests.test_lead_auto_price import NOW, PRICE

stand = rollback.case
FIRST = "first@operators.example"
SECOND = "second@operators.example"


async def _take(
    stand: rollback._Case, reply_id: int, author: str, ready: asyncio.Barrier | None = None
) -> str:
    async with stand.factory() as session:
        if ready is not None:
            await ReplyRepository(session).reply(reply_id)
            await ready.wait()
        result = await routes.take_lead(reply_id, UserModel(email=author), session)
        assert result.reviewed_by == author
        assert result.handoff == "off"
        return author


async def _one_deal(stand: rollback._Case, author: str) -> None:
    assert stand.queued
    async with stand.factory() as session:
        row = (await session.scalars(select(LeadKommoModel))).one()
        assert row.reply_id == stand.reply_id
        assert row.started_by == author
        assert set(stand.queued) == {row.id}
        row_id = row.id
        thread_id = row.thread_id
    for queued in stand.queued:
        result = await jobs.run(queued)
        assert result["state"] == handoff.State.DONE.value
        assert result["kommo_lead_id"] == rollback.CREATED.id
    assert (await jobs.run(row_id))["kommo_lead_id"] == rollback.CREATED.id
    stand.gateway.create_complex_lead.assert_awaited_once()
    stand.alert.assert_not_awaited()
    async with stand.factory() as fresh:
        saved = (await fresh.scalars(select(LeadKommoModel))).one()
        assert saved.id == row_id
        assert saved.attempts == 1
        assert saved.kommo_lead_id == rollback.CREATED.id
        assert saved.started_by == author
        view = await threads.one_thread(thread_id, UserModel(email=FIRST), fresh)
        assert view.lead_kommo is not None
        assert view.lead_kommo.id == row_id
        assert view.lead_kommo.by == author
        assert view.lead_kommo.kommo_lead_id == rollback.CREATED.id


async def _another_reply(stand: rollback._Case, *, new_thread: bool) -> int:
    async with stand.factory() as session:
        original = await ReplyRepository(session).reply(stand.reply_id)
        assert original.thread_id is not None
        assert original.from_email
        thread = await session.get(ThreadModel, original.thread_id)
        assert thread is not None
        address = "other@advertiser.example"
        if new_thread:
            campaign = CampaignModel(stage=Stage.ADVERTISERS, name="second offer")
            session.add(campaign)
            await session.flush()
            thread = ThreadModel(
                domain_id=thread.domain_id,
                campaign_id=campaign.id,
                contact_id=thread.contact_id,
            )
            session.add(thread)
            await session.flush()
            assert thread.id != original.thread_id
            address = original.from_email.upper()
        else:
            assert address != original.from_email
        reply = ReplyModel(
            thread_id=thread.id,
            kind=ReplyKind.HUMAN,
            from_email=address,
            raw_body=PRICE,
        )
        session.add(reply)
        await session.flush()
        reply_id = reply.id
        await session.commit()
        return reply_id


async def test_two_operators_see_the_winner(stand: rollback._Case) -> None:
    """Оба оператора прочли ответ до решения. Проигравший видит автора решения."""
    ready = asyncio.Barrier(2)
    async with asyncio.timeout(15):
        results = await asyncio.gather(
            _take(stand, stand.reply_id, FIRST, ready),
            _take(stand, stand.reply_id, SECOND, ready),
            return_exceptions=True,
        )
    [winner] = [result for result in results if isinstance(result, str)]
    [refusal] = [result for result in results if isinstance(result, LeadError)]
    assert winner in {FIRST, SECOND}
    assert "уже в работе" in str(refusal)
    assert winner in str(refusal)
    assert len(stand.queued) == 1
    async with stand.factory() as fresh:
        reply = await ReplyRepository(fresh).reply(stand.reply_id)
        assert reply.reviewed_by == winner
    await _one_deal(stand, winner)


async def test_auto_and_manual_take_share_the_pending_deal(stand: rollback._Case) -> None:
    """Оператор забирает лид модели до исполнения задачи. Все задачи создают одну сделку."""
    read = Read(kind=Kind.PRICE_QUESTION, quote=PRICE, confidence=1.0)
    async with stand.factory() as auto:
        reply = await ReplyRepository(auto).reply(stand.reply_id)
        assert lead_auto.gate(read) is None
        handed, reason = await lead_auto.hand(auto, reply, read, now=NOW)
        assert handed is not None
        assert reason is None
        await auto.commit()
        await lead_auto.queue_after(handed)
    assert stand.queued == [handed.row_id]
    assert await _take(stand, stand.reply_id, FIRST) == FIRST
    async with stand.factory() as fresh:
        saved = await ReplyRepository(fresh).reply(stand.reply_id)
        assert saved.reviewed_by == FIRST
    await _one_deal(stand, MODEL_BY)


async def test_changed_mailbox_keeps_first_deal(stand: rollback._Case) -> None:
    """Другой адрес в прежнем диалоге не меняет исходный ответ сделки."""
    assert await _take(stand, stand.reply_id, FIRST) == FIRST
    assert len(stand.queued) == 1
    await jobs.run(stand.queued[0])
    second = await _another_reply(stand, new_thread=False)
    assert await _take(stand, second, SECOND) == SECOND
    assert len(stand.queued) == 1
    await _one_deal(stand, FIRST)


async def test_same_person_in_new_thread_keeps_first_deal(stand: rollback._Case) -> None:
    """Прежний ключ только по переписке создавал вторую строку для того же адреса."""
    assert await _take(stand, stand.reply_id, FIRST) == FIRST
    assert len(stand.queued) == 1
    await jobs.run(stand.queued[0])
    second = await _another_reply(stand, new_thread=True)
    assert await _take(stand, second, SECOND) == SECOND
    assert len(stand.queued) == 1
    await _one_deal(stand, FIRST)
    await _check_both_cards(stand, second, FIRST)


async def _check_both_cards(stand: rollback._Case, second: int, author: str) -> None:
    async with stand.factory() as fresh:
        row = (await fresh.scalars(select(LeadKommoModel))).one()
        replies = ReplyRepository(fresh)
        original = await replies.reply(stand.reply_id)
        other = await replies.reply(second)
        assert original.thread_id != other.thread_id
        for reply in (original, other):
            assert reply.thread_id is not None
            view = await threads.one_thread(reply.thread_id, UserModel(email=SECOND), fresh)
            assert view.lead_kommo is not None
            assert view.lead_kommo.id == row.id
            assert view.lead_kommo.reply_id == row.reply_id
            assert view.lead_kommo.by == author
            assert view.lead_kommo.state == handoff.State.DONE.value
            assert view.lead_kommo.kommo_lead_id == rollback.CREATED.id


async def test_changed_mailbox_in_new_thread_keeps_first_deal(stand: rollback._Case) -> None:
    """После смены адреса в первом диалоге новый диалог сохраняет исходную сделку."""
    assert await _take(stand, stand.reply_id, FIRST) == FIRST
    assert len(stand.queued) == 1
    row_id = stand.queued[0]
    assert (await jobs.run(row_id))["kommo_lead_id"] == rollback.CREATED.id
    changed = await _another_reply(stand, new_thread=False)
    assert await _take(stand, changed, SECOND) == SECOND
    assert stand.queued == [row_id]
    third = await _another_reply(replace(stand, reply_id=changed), new_thread=True)
    async with stand.factory() as fresh:
        replies = ReplyRepository(fresh)
        original = await replies.reply(stand.reply_id)
        other = await replies.reply(changed)
        latest = await replies.reply(third)
        assert original.thread_id == other.thread_id
        assert latest.thread_id != other.thread_id
        assert original.from_email
        assert other.from_email
        assert latest.from_email
        assert original.from_email.lower() != other.from_email.lower()
        assert latest.from_email.lower() == other.from_email.lower()
        assert other.reviewed_by == SECOND
    assert await _take(stand, third, SECOND) == SECOND
    assert stand.queued == [row_id]
    await _one_deal(stand, FIRST)
    await _check_both_cards(stand, third, FIRST)


async def test_mailbox_change_in_middle_thread_keeps_first_deal(stand: rollback._Case) -> None:
    """Три диалога A → A/B → B сохраняют передачу первого оператора."""
    assert await _take(stand, stand.reply_id, FIRST) == FIRST
    assert len(stand.queued) == 1
    row_id = stand.queued[0]
    assert (await jobs.run(row_id))["kommo_lead_id"] == rollback.CREATED.id
    middle = await _another_reply(stand, new_thread=True)
    assert await _take(stand, middle, SECOND) == SECOND
    assert stand.queued == [row_id]
    changed = await _another_reply(replace(stand, reply_id=middle), new_thread=False)
    assert await _take(stand, changed, SECOND) == SECOND
    assert stand.queued == [row_id]
    third = await _another_reply(replace(stand, reply_id=changed), new_thread=True)
    async with stand.factory() as fresh:
        replies = ReplyRepository(fresh)
        original = await replies.reply(stand.reply_id)
        repeated = await replies.reply(middle)
        other = await replies.reply(changed)
        latest = await replies.reply(third)
        assert len({original.thread_id, repeated.thread_id, latest.thread_id}) == 3
        assert repeated.thread_id == other.thread_id
        assert original.from_email
        assert repeated.from_email
        assert other.from_email
        assert latest.from_email
        assert original.from_email.lower() == repeated.from_email.lower()
        assert repeated.from_email.lower() != other.from_email.lower()
        assert other.from_email.lower() == latest.from_email.lower()
        assert repeated.reviewed_by == SECOND
        assert other.reviewed_by == SECOND
        assert latest.reviewed_at is None
    assert await _take(stand, third, SECOND) == SECOND
    assert stand.queued == [row_id]
    await _one_deal(stand, FIRST)
    await _check_both_cards(stand, middle, FIRST)
    await _check_both_cards(stand, third, FIRST)


async def test_waiting_mailbox_does_not_link_another_deal(stand: rollback._Case) -> None:
    """Адрес ждущего ответа в первой переписке ещё не относится к её передаче."""
    assert await _take(stand, stand.reply_id, FIRST) == FIRST
    assert len(stand.queued) == 1
    row_id = stand.queued[0]
    assert (await jobs.run(row_id))["kommo_lead_id"] == rollback.CREATED.id
    waiting = await _another_reply(stand, new_thread=False)
    third = await _another_reply(replace(stand, reply_id=waiting), new_thread=True)
    async with stand.factory() as session:
        repository = ReplyRepository(session)
        pending = await repository.reply(waiting)
        assert pending.reviewed_at is None
        reply = await repository.reply(third)
        assert reply.thread_id is not None
        assert reply.thread_id != pending.thread_id
        assert pending.from_email
        assert reply.from_email
        assert pending.from_email.lower() == reply.from_email.lower()
        await repository.take_lead(reply, by=SECOND, now=NOW)
        await session.commit()
    async with stand.factory() as fresh:
        saved = await ReplyRepository(fresh).reply(third)
        assert saved.thread_id is not None
        view = await threads.one_thread(saved.thread_id, UserModel(email=SECOND), fresh)
        assert view.lead_kommo is None
    assert stand.queued == [row_id]
    await _one_deal(stand, FIRST)


async def test_blank_address_does_not_link_another_deal(stand: rollback._Case) -> None:
    """Пробельный адрес взятого ответа не связывает две переписки рекламодателя."""
    assert await _take(stand, stand.reply_id, FIRST) == FIRST
    assert len(stand.queued) == 1
    row_id = stand.queued[0]
    assert (await jobs.run(row_id))["kommo_lead_id"] == rollback.CREATED.id
    second = await _another_reply(stand, new_thread=True)
    async with stand.factory() as session:
        repository = ReplyRepository(session)
        reply = await repository.reply(second)
        reply.from_email = "   "
        await repository.take_lead(reply, by=SECOND, now=NOW)
        await session.commit()
    async with stand.factory() as fresh:
        saved = await ReplyRepository(fresh).reply(second)
        assert saved.thread_id is not None
        assert saved.from_email == "   "
        assert saved.reviewed_at is not None
        assert saved.reviewed_by == SECOND
        assert saved.decision is None
        view = await threads.one_thread(saved.thread_id, UserModel(email=SECOND), fresh)
        assert view.lead_kommo is None
        row = (await fresh.scalars(select(LeadKommoModel))).one()
        assert row.thread_id != saved.thread_id
        assert row.id == row_id
        assert row.reply_id == stand.reply_id
        assert row.kommo_lead_id == rollback.CREATED.id
    assert stand.queued == [row_id]
    stand.gateway.create_complex_lead.assert_awaited_once()
    stand.alert.assert_not_awaited()


async def test_two_threads_start_together(stand: rollback._Case) -> None:
    """Два независимых решения одного рекламодателя сходятся на одной передаче."""
    second = await _another_reply(stand, new_thread=True)
    ready = asyncio.Barrier(2)
    async with asyncio.timeout(15), asyncio.TaskGroup() as tasks:
        left = tasks.create_task(_take(stand, stand.reply_id, FIRST, ready))
        right = tasks.create_task(_take(stand, second, SECOND, ready))
    assert (left.result(), right.result()) == (FIRST, SECOND)
    async with stand.factory() as fresh:
        saved = (await fresh.scalars(select(LeadKommoModel))).one()
        authors = {stand.reply_id: FIRST, second: SECOND}
        assert saved.started_by == authors[saved.reply_id]
        winner = saved.started_by
        first_reply = saved.reply_id
    await _one_deal(replace(stand, reply_id=first_reply), winner)
    await _check_both_cards(stand, second, winner)


async def test_auto_and_operator_start_together(stand: rollback._Case) -> None:
    """Модель и оператор начинают с одного нерешённого ответа на разных соединениях."""
    ready = asyncio.Barrier(2)
    read = Read(kind=Kind.PRICE_QUESTION, quote=PRICE, confidence=1.0)

    async def automatic() -> bool:
        async with stand.factory() as session:
            reply = await ReplyRepository(session).reply(stand.reply_id)
            assert reply.reviewed_at is None
            assert lead_auto.gate(read) is None
            await ready.wait()
            handed, reason = await lead_auto.hand(session, reply, read, now=NOW)
            assert (handed is None) == (reason is not None)
            await session.commit()
            await lead_auto.queue_after(handed)
            return handed is not None

    async with asyncio.timeout(15):
        automatic_won, manual = await asyncio.gather(
            automatic(),
            _take(stand, stand.reply_id, FIRST, ready),
            return_exceptions=True,
        )
    assert isinstance(automatic_won, bool)
    if automatic_won:
        if isinstance(manual, LeadError):
            assert "уже в работе" in str(manual)
            assert MODEL_BY in str(manual)
        else:
            assert manual == FIRST
        await _one_deal(stand, MODEL_BY)
    else:
        assert manual == FIRST
        await _one_deal(stand, FIRST)


def _wire(
    stand: rollback._Case, monkeypatch: pytest.MonkeyPatch, body: bytes
) -> list[httpx.Request]:
    """Вернуть штатный клиент вместо заглушки Д03. Подставить только транспорт шлюза."""
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert request.method == "POST"
        assert str(request.url) == gateway.URL
        return httpx.Response(200, content=body)

    def isolated_http() -> httpx.AsyncClient:
        client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        stand.clients.append(client)
        return client

    gateway._configure(monkeypatch, "live")
    monkeypatch.setattr(jobs, "_http", isolated_http)
    monkeypatch.setattr(jobs, "lead_client", real_lead_client)
    return requests


async def _unconfirmed_card(stand: rollback._Case, row_id: int) -> int:
    async with stand.factory() as fresh:
        row = (await fresh.scalars(select(LeadKommoModel))).one()
        assert row.id == row_id
        assert row.reply_id == stand.reply_id
        assert row.claimed_at is None
        assert row.done_at is None
        assert row.due_at is None
        assert row.kommo_lead_id is None
        alarm = rollback._assert_attempt_alarm(row, 1)
        view = await threads.one_thread(row.thread_id, UserModel(email=SECOND), fresh)
        card = view.lead_kommo
        assert card is not None
        assert card.id == row_id
        assert card.reply_id == stand.reply_id
        assert card.state == handoff.State.UNCONFIRMED.value
        assert card.kommo_lead_id is None
        assert card.deal_url is None
        assert card.words == alarm
        assert "не подтверждена" in card.words
        assert "проверить в Kommo" in card.words
        assert "echo.example" not in card.words
        return row.thread_id


async def _no_second_request(stand: rollback._Case, row_id: int) -> None:
    later = datetime.now(UTC) + timedelta(days=1)
    async with stand.factory() as session:
        reply = await ReplyRepository(session).reply(stand.reply_id)
        sent = await lead_kommo_api.send_again(session, reply, by=SECOND)
        assert not sent.moved
        assert sent.code == handoff.State.UNCONFIRMED.value
    assert await jobs.retry_pass(now=later) == []
    repeated = await jobs.run(row_id)
    assert repeated["state"] == handoff.State.UNCONFIRMED.value
    assert repeated["kommo_lead_id"] is None
    assert stand.queued == [row_id]


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(b"", id="empty"),
        pytest.param(b'{"success":true}', id="missing-number"),
        pytest.param(b'{"success":true,"lead_id":0}', id="zero"),
        pytest.param(
            b'[{"success":true,"lead_id":701},{"success":true,"lead_id":702}]',
            id="two-deals",
        ),
        pytest.param(b"<html>echo.example</html>", id="not-json"),
        pytest.param(b'{"success":true,"lead_id":9223372036854775808}', id="overflow"),
    ],
)
async def test_bad_gateway_reply_needs_manual_check(
    stand: rollback._Case, monkeypatch: pytest.MonkeyPatch, body: bytes
) -> None:
    requests = _wire(stand, monkeypatch, body)
    await _take(stand, stand.reply_id, FIRST)
    [row_id] = stand.queued
    result = await jobs.run(row_id)
    assert result["state"] == handoff.State.UNCONFIRMED.value
    assert result["kommo_lead_id"] is None
    assert len(requests) == 1
    thread_id = await _unconfirmed_card(stand, row_id)
    await _no_second_request(stand, row_id)
    assert await _unconfirmed_card(stand, row_id) == thread_id
    stand.alert.assert_awaited_once()
    message = stand.alert.await_args_list[0].args[0]
    assert "не подтверждена" in message
    assert "echo.example" not in message
    assert len(requests) == 1
    args = ["--thread", str(thread_id), "--reply", str(stand.reply_id), "--checked-deal"]
    await jobs.confirm_command([*args, "701"])
    with pytest.raises(SystemExit) as refused:
        await jobs.confirm_command([*args, "702"])
    assert refused.value.code == 2
    async with stand.factory() as fresh:
        saved = (await fresh.scalars(select(LeadKommoModel))).one()
        assert saved.id == row_id
        assert saved.state == handoff.State.DONE.value
        assert saved.kommo_lead_id == 701
        assert saved.done_at is not None
        assert saved.last_error is None
        assert saved.due_at is None
        assert saved.attempts == 1
        assert saved.started_by == FIRST
        view = await threads.one_thread(thread_id, UserModel(email=SECOND), fresh)
        assert view.lead_kommo is not None
        assert view.lead_kommo.state == handoff.State.DONE.value
        assert view.lead_kommo.kommo_lead_id == 701
        assert view.lead_kommo.words == "сделка №701"
    assert (await jobs.run(row_id))["kommo_lead_id"] == 701
    assert len(requests) == 1
    assert stand.queued == [row_id]
    stand.alert.assert_awaited_once()
    stand.gateway.create_complex_lead.assert_not_awaited()


async def test_gateway_format_warning_keeps_response_out_of_logs(
    stand: rollback._Case, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    requests = _wire(stand, monkeypatch, b"<html>echo.example</html>")
    row_id = await stand.hand()
    with caplog.at_level(logging.WARNING, logger=handoff.__name__):
        result = await jobs.run(row_id)
    assert result["state"] == handoff.State.UNCONFIRMED.value
    thread_id = await _unconfirmed_card(stand, row_id)
    [record] = [item for item in caplog.records if item.name == handoff.__name__]
    assert record.levelno == logging.WARNING
    assert "нужна ручная сверка" in record.getMessage()
    assert vars(record)["lead_kommo"] == row_id
    assert vars(record)["thread_id"] == thread_id
    assert record.exc_info is None
    assert "echo.example" not in caplog.text
    assert "echo.example" not in repr(vars(record))
    assert len(requests) == 1
    stand.alert.assert_awaited_once()


async def test_gateway_confirms_one_number(
    stand: rollback._Case, monkeypatch: pytest.MonkeyPatch
) -> None:
    requests = _wire(stand, monkeypatch, b'{"success":true,"lead_id":703}')
    row_id = await stand.hand()
    result = await jobs.run(row_id)
    assert result["state"] == handoff.State.DONE.value
    assert result["kommo_lead_id"] == 703
    assert (await jobs.run(row_id))["kommo_lead_id"] == 703
    assert len(requests) == 1
    stand.alert.assert_not_awaited()


async def test_manual_check_module_entrypoint(
    stand: rollback._Case, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Консоль закрывает передачу в отдельном цикле событий на временной базе Д03."""
    requests = _wire(stand, monkeypatch, b"")
    row_id = await stand.hand()
    result = await jobs.run(row_id)
    assert result["state"] == handoff.State.UNCONFIRMED.value
    thread_id = await _unconfirmed_card(stand, row_id)
    assert len(requests) == 1
    argv = [
        jobs.__file__,
        "--thread",
        str(thread_id),
        "--reply",
        str(stand.reply_id),
        "--checked-deal",
        "704",
    ]
    configure_logs = Mock()
    unexpected_http = AsyncMock(side_effect=AssertionError("Сверка не отправляет HTTP"))
    with monkeypatch.context() as patch:
        patch.setattr(sys, "argv", argv)
        patch.setattr(logs, "setup_logging", configure_logs)
        # При запуске файла заново импортируется фабрика движка. Берём фабрику стенда.
        patch.setattr(sqlalchemy_asyncio, "create_async_engine", jobs.create_async_engine)
        patch.setattr(httpx.AsyncClient, "send", unexpected_http)
        await asyncio.to_thread(runpy.run_path, jobs.__file__, run_name="__main__")
    configure_logs.assert_called_once_with()
    unexpected_http.assert_not_called()
    async with stand.factory() as fresh:
        saved = (await fresh.scalars(select(LeadKommoModel))).one()
        assert saved.id == row_id
        assert saved.reply_id == stand.reply_id
        assert saved.state == handoff.State.DONE.value
        assert saved.kommo_lead_id == 704
        assert saved.done_at is not None
        assert saved.last_error is None
        assert saved.due_at is None
        assert saved.attempts == 1
        view = await threads.one_thread(thread_id, UserModel(email=SECOND), fresh)
        assert view.lead_kommo is not None
        assert view.lead_kommo.kommo_lead_id == 704
    assert (await jobs.run(row_id))["kommo_lead_id"] == 704
    assert len(requests) == 1
    assert stand.queued == [row_id]
    stand.alert.assert_awaited_once()


async def test_manual_check_rejects_wrong_numbers_and_active_attempt(
    stand: rollback._Case,
) -> None:
    row_id = await stand.hand()
    stand.gateway.create_complex_lead.return_value = replace(rollback.CREATED, id=0)
    assert (await jobs.run(row_id))["state"] == handoff.State.UNCONFIRMED.value
    thread_id = await _unconfirmed_card(stand, row_id)
    async with stand.factory() as session:
        for reply_id, deal_id in (
            (stand.reply_id, 0),
            (stand.reply_id, 2**63),
            (stand.reply_id + 1, 701),
        ):
            assert not await jobs.confirm_checked(
                session, thread_id=thread_id, reply_id=reply_id, deal_id=deal_id
            )
        row = await session.get(LeadKommoModel, row_id)
        assert row is not None
        row.claimed_at = NOW
        await session.flush()
        assert not await jobs.confirm_checked(
            session, thread_id=thread_id, reply_id=stand.reply_id, deal_id=701
        )
        assert row.state == handoff.State.UNCONFIRMED.value
        assert row.kommo_lead_id is None
    stand.gateway.create_complex_lead.assert_awaited_once()
