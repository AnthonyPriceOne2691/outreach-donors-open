"""Лид рекламодателя в Kommo: строка на переписку, сделка через шлюз, исходы, повтор, проход.

Мир — как у вебхука лидов (`tests/test_lead_handoff.py`): база настоящая, лид — ответ человека на оффер
рекламодателю. Kommo — настоящий клиент шлюза (`KommoGateway`) с тегом лидов поверх подставного
транспорта (`Script`): видно каждый запрос шлюза. Тревоги — список.
"""

from __future__ import annotations

import dataclasses
from datetime import datetime, timedelta

import httpx
import pytest
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from backend.config import outreach as outreach_cfg
from backend.config import sales as sales_cfg
from backend.features.core.domain import ReplyDecision
from backend.features.core.models.lead_kommo import LeadKommoModel
from backend.features.core.models.outreach import ReplyModel
from backend.features.lead_kommo import handoff as lead_kommo
from backend.features.lead_kommo import jobs
from backend.features.replies import lead_handoff
from backend.features.sales import handoff_jobs
from backend.features.sales.kommo import KommoGateway, Pace
from backend.features.sales.kommo_types import KommoRefusedError
from backend.workers import reaper
from httpx import AsyncClient
from redis.exceptions import RedisError
from sqlalchemy import Connection, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from tests.conftest import bearer
from tests.migration_helpers import load_migration
from tests.test_lead_handoff import _lead, admin_token
from tests.test_letters_advertisers import NOW
from tests.test_sales_handoff import Alerts
from tests.test_sales_kommo import Script
from tests.test_sales_kommo_gateway import ACCOUNT, _failed, _made

__all__ = ["admin_token"]  # фикстура входа админа — отсюда её видит pytest

ADV_TAG = "email-adv-check"
REVISION = "4c1d0a7e9b35_lead_kommo.py"
BY = "человек@site-sample.com"
LATER = NOW + timedelta(seconds=sales_cfg.HANDOFF_RETRY_SEC + 60)


@pytest.fixture
def tagged(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(outreach_cfg, "LEAD_KOMMO_TAG", ADV_TAG)


async def _row(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> LeadKommoModel:
    reply_id = await _lead(session, monkeypatch)
    reply = await session.get(ReplyModel, reply_id)
    assert reply is not None
    row = await lead_kommo.start(session, reply, by=BY, now=NOW)
    await session.commit()
    assert row is not None
    return row


def _due(row: LeadKommoModel) -> datetime | None:
    """Срок строки — функцией: проверка выше сузила бы поле до `None` и для этой."""
    return row.due_at


async def _process(
    session: AsyncSession,
    row: LeadKommoModel,
    *replies: httpx.Response,
    alerts: Alerts | None = None,
) -> tuple[Script, Alerts]:
    script, told = Script(*replies), alerts if alerts is not None else Alerts()
    async with httpx.AsyncClient(transport=httpx.MockTransport(script)) as http:
        pace = Pace(7, clock=script.clock.time, sleep=script.clock.sleep)
        gateway = KommoGateway(http, dataclasses.replace(ACCOUNT, tag=ADV_TAG), pace=pace)
        await lead_kommo.process(session, row.id, gateway, told, now=NOW)
    await session.refresh(row)
    return script, told


@pytest.mark.usefixtures("filled_legal")
async def test_no_tag_no_row(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    """Тег не задан — в Kommo не уходит: строки нет, задаче делать нечего."""
    monkeypatch.setattr(outreach_cfg, "LEAD_KOMMO_TAG", "")
    reply_id = await _lead(session, monkeypatch)
    reply = await session.get(ReplyModel, reply_id)
    assert reply is not None
    assert await lead_kommo.start(session, reply, by=BY, now=NOW) is None
    assert await session.scalar(select(func.count()).select_from(LeadKommoModel)) == 0
    assert await lead_kommo.due(session, now=LATER) == []


@pytest.mark.usefixtures("tagged", "filled_legal")
async def test_one_row_per_thread(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    """Второе «взять» в той же переписке строки не заводит — та же строка, вторая сделка невозможна."""
    row = await _row(session, monkeypatch)
    reply = await session.get(ReplyModel, row.reply_id)
    assert reply is not None
    again = await lead_kommo.start(session, reply, by="другой@site-sample.com", now=NOW)
    assert again is not None
    assert again.id == row.id
    assert again.started_by == BY
    assert row.state == "pending"
    assert row.due_at is not None


@pytest.mark.usefixtures("tagged", "filled_legal")
async def test_deal_through_gateway(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    """Сделка: учётка шлюза продаж с тегом лидов; номер — в строку; повтор задачи шлюз не зовёт."""
    row = await _row(session, monkeypatch)
    script, alerts = await _process(session, row, _made(lead_id=9341))
    assert (row.state, row.kommo_lead_id, row.attempts) == ("done", 9341, 1)
    assert row.done_at == NOW
    assert row.due_at is None
    assert row.claimed_at is None
    body = script.body(0)
    assert body["lead_tag"] == ADV_TAG
    assert body["contact"]["tag"] == ADV_TAG
    assert (body["pipeline_id"], body["status_id"]) == (ACCOUNT.pipeline_id, ACCOUNT.status_id)
    assert body["site"].startswith("https://")
    assert "Ответ рекламодателя из рассылки" in body["note"]
    assert f"/threads/{row.thread_id}" in body["note"] or f"№{row.thread_id}" in body["note"]
    assert alerts == []
    await _process(session, row)  # пустой сценарий: запрос к шлюзу уронил бы тест
    assert row.state == "done"
    assert row.attempts == 1
    assert lead_kommo.said(row) == "сделка №9341"


@pytest.mark.usefixtures("tagged", "filled_legal")
async def test_busy_gateway_retries_and_recovers(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Шлюз занят (429) — повтор проходом, одна тревога на смену; после — сделка и «после повтора»."""
    row = await _row(session, monkeypatch)
    _, alerts = await _process(session, row, httpx.Response(429))
    assert row.state == "retry"
    assert row.due_at is not None
    assert len(alerts) == 1
    assert "повторяем" in alerts[0]
    await _process(session, row, httpx.Response(429), alerts=alerts)
    assert row.state == "retry"
    assert len(alerts) == 1
    await _process(session, row, _made(lead_id=77), alerts=alerts)
    assert (row.state, row.kommo_lead_id, row.attempts) == ("done", 77, 3)
    assert len(alerts) == 2
    assert "после повтора" in alerts[1]


@pytest.mark.usefixtures("tagged", "filled_legal")
async def test_server_error_is_unconfirmed(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """5xx после отправки — сделка могла создаться: повтора нет ни проходом, ни кнопкой."""
    row = await _row(session, monkeypatch)
    _, alerts = await _process(session, row, httpx.Response(502))
    assert row.state == "unconfirmed"
    assert row.due_at is None
    assert len(alerts) == 1
    assert "проверить в Kommo" in alerts[0]
    assert lead_kommo.again(row, now=NOW) is False
    assert await lead_kommo.due(session, now=LATER) == []
    assert "проверить в Kommo руками" in lead_kommo.said(row)


@pytest.mark.usefixtures("tagged", "filled_legal")
async def test_refusal_fails_and_button_retries(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Отказ ключа — `failed` с тревогой; «Передать в CRM ещё раз» после починки — снова в работу."""
    row = await _row(session, monkeypatch)
    _, alerts = await _process(session, row, _failed(401, "bad key"))
    assert row.state == "failed"
    assert row.due_at is None
    assert row.last_error is not None
    assert "ключ" in row.last_error
    assert len(alerts) == 1
    assert lead_kommo.said(row).startswith("отказ: ")
    assert lead_kommo.again(row, now=NOW) is True
    await session.commit()
    assert row.state == "pending"
    assert _due(row) == NOW + timedelta(seconds=sales_cfg.HANDOFF_RETRY_SEC)
    await _process(session, row, _made(lead_id=5))
    assert row.state == "done"
    assert row.kommo_lead_id == 5


@pytest.mark.usefixtures("tagged", "filled_legal")
async def test_due_takes_rows_whose_time_came(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Проход берёт строку, чей срок наступил, и сдвигает срок; рано — не берёт."""
    row = await _row(session, monkeypatch)
    assert await lead_kommo.due(session, now=NOW) == []
    assert await lead_kommo.due(session, now=LATER) == [row.id]
    await session.refresh(row)
    assert row.due_at is not None
    assert row.due_at > LATER
    assert await lead_kommo.due(session, now=LATER) == []  # срок сдвинут — второй круг не берёт


class _Engine:
    """Движок прохода: сессии берутся из транзакции теста, закрывать нечего."""

    async def dispose(self) -> None:
        return None


@pytest.fixture
def pass_in_test(monkeypatch: pytest.MonkeyPatch, session: AsyncSession) -> None:
    """Проход повторов работает в транзакции теста."""
    monkeypatch.setattr(jobs, "create_async_engine", lambda _dsn: _Engine())
    monkeypatch.setattr(
        jobs,
        "async_sessionmaker",
        lambda _engine, **_kw: async_sessionmaker(bind=session.bind, expire_on_commit=False),
    )


@pytest.mark.usefixtures("tagged", "filled_legal", "pass_in_test")
async def test_retry_pass_queues_rows_whose_time_came(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, kommo_queue: _Queued
) -> None:
    """Проход ставит в очередь продаж строки, чей срок наступил; второй круг их не берёт."""
    row = await _row(session, monkeypatch)
    assert await jobs.retry_pass(now=NOW) == []
    assert await jobs.retry_pass(now=LATER) == [row.id]
    assert await jobs.retry_pass(now=LATER) == []
    assert kommo_queue == [row.id]


@pytest.mark.usefixtures("filled_legal")
async def test_retry_pass_is_off_without_tag(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, kommo_queue: _Queued
) -> None:
    """Тег убрали — круга нет: базу не трогает, записи ждут, пока Kommo снова включат."""
    monkeypatch.setattr(outreach_cfg, "LEAD_KOMMO_TAG", "")

    def no_engine(_dsn: str) -> _Engine:
        raise AssertionError("проход без тега не должен открывать базу")

    monkeypatch.setattr(jobs, "create_async_engine", no_engine)
    assert await jobs.retry_pass(now=LATER) == []
    assert kommo_queue == []


@pytest.mark.usefixtures("tagged", "filled_legal", "pass_in_test")
async def test_retry_pass_with_queue_down_logs_and_waits(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Очередь не ответила — строка в журнал, а не сбой круга: срок сдвинут, возьмёт следующий."""
    row = await _row(session, monkeypatch)

    def down(_row_id: int) -> None:
        raise RedisError("нет связи")

    monkeypatch.setattr(jobs, "queue", down)
    assert await jobs.retry_pass(now=LATER) == []
    assert "повтор сделки рекламодателя в Kommo не поставлен" in caplog.text
    await session.refresh(row)
    assert row.due_at is not None
    assert row.due_at > LATER


async def test_reaper_runs_lead_pass_even_when_sales_pass_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Цикл повторов процесса разбора: сначала продажи, потом сделки рекламодателей — и тогда, когда
    проход продаж упал."""
    called: list[str] = []

    async def sales_pass() -> None:
        called.append("продажи")
        raise RuntimeError("база продаж")

    async def lead_pass() -> list[int]:
        called.append("рекламодатели")
        return []

    monkeypatch.setattr(handoff_jobs, "retry_pass", sales_pass)
    monkeypatch.setattr(jobs, "retry_pass", lead_pass)
    with pytest.raises(RuntimeError, match="база продаж"):
        await reaper.retry_handoffs()
    assert called == ["продажи", "рекламодатели"]


@pytest.mark.usefixtures("tagged", "filled_legal")
async def test_refused_lead_is_not_sent(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Лид, ушедший в отказ до задачи, в Kommo не идёт: карточки лида у него нет."""
    row = await _row(session, monkeypatch)
    reply = await session.get(ReplyModel, row.reply_id)
    assert reply is not None
    reply.decision = ReplyDecision.REFUSED.value
    await session.commit()
    script, _ = await _process(session, row)
    assert script.requests == []
    assert row.state == "failed"
    assert "не лид" in (row.last_error or "")


@pytest.mark.usefixtures("tagged", "filled_legal")
async def test_gateway_missing_means_refusal(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Тег задан, а Kommo продаж не через шлюз — не тишина: отказ словами настройки и тревога."""
    monkeypatch.setattr(sales_cfg, "KOMMO_PROVIDER", "fixture")
    row = await _row(session, monkeypatch)
    alerts = Alerts()
    async with httpx.AsyncClient(transport=httpx.MockTransport(Script())) as http:
        client = jobs.lead_client(http)
        await lead_kommo.process(session, row.id, client, alerts, now=NOW)
    await session.refresh(row)
    assert row.state == "failed"
    assert "SALES_KOMMO_GATEWAY_URL" in (row.last_error or "")
    assert len(alerts) == 1
    # Поиска и примечаний у такого клиента нет (`can`), но и они — отказ словами настройки.
    with pytest.raises(KommoRefusedError, match="SALES_KOMMO_GATEWAY_URL"):
        await client.find_contact("человек@site-sample.com")
    with pytest.raises(KommoRefusedError, match="SALES_KOMMO_GATEWAY_URL"):
        await client.add_note(1, "примечание")


def test_note_carries_letter_offer_and_link(monkeypatch: pytest.MonkeyPatch) -> None:
    """Примечание: письмо (не длиннее предела), что предлагали и ссылка на диалог."""
    monkeypatch.setattr(sales_cfg, "APP_URL", "https://app.example.test")
    card = lead_handoff.LeadCard(
        lead_id=1,
        received_at="",
        advertiser="adv.example",
        from_email="anna@adv.example",
        subject="",
        text="x" * (lead_kommo.TEXT_LIMIT + 50),
        taken_by="",
        taken_at="",
        donor_host="donor.example",
        page_url="https://donor.example/p",
        anchor="анкор",
        campaign="Тест",
    )
    text = lead_kommo.note(card, name="Анна", at=NOW, thread_id=42)
    assert "Кто написал: Анна <anna@adv.example>" in text
    assert "x" * lead_kommo.TEXT_LIMIT in text
    assert "x" * (lead_kommo.TEXT_LIMIT + 1) not in text
    assert "размещение на donor.example, страница https://donor.example/p, анкор «анкор»" in text
    assert text.endswith("Диалог в сервисе: https://app.example.test/threads/42")


class _Queued(list[int]):
    """Задачи сделки в Kommo, поставленные кнопками: номера строк."""

    def __call__(self, row_id: int) -> None:
        self.append(row_id)


@pytest.fixture
def kommo_queue(monkeypatch: pytest.MonkeyPatch) -> _Queued:
    fake = _Queued()
    monkeypatch.setattr("backend.features.lead_kommo.jobs.queue", fake)
    return fake


@pytest.mark.usefixtures("tagged", "filled_legal")
class TestButtons:
    async def test_take_starts_one_deal_per_thread(
        self,
        client: AsyncClient,
        admin_token: str,
        session: AsyncSession,
        kommo_queue: _Queued,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """«Взять в работу» — запись и задача; переписка показывает состояние словами."""
        monkeypatch.setattr(outreach_cfg, "LEAD_WEBHOOK_URL", "")
        reply_id = await _lead(session, monkeypatch)
        taken = await client.post(f"/api/replies/{reply_id}/lead", headers=bearer(admin_token))
        assert taken.status_code == 200, taken.text
        assert taken.json()["kommo"] == "queued"
        row = await session.scalar(select(LeadKommoModel))
        assert row is not None
        assert kommo_queue == [row.id]
        assert row.started_by == "админ@site-sample.com"
        view = await client.get(f"/api/threads/{row.thread_id}", headers=bearer(admin_token))
        assert view.status_code == 200, view.text
        assert view.json()["lead_kommo"]["words"] == "запись ждёт задачи"
        assert view.json()["lead_kommo"]["state"] == "pending"

    async def test_send_again_only_after_refusal(
        self,
        client: AsyncClient,
        admin_token: str,
        session: AsyncSession,
        kommo_queue: _Queued,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Сделка есть — «ещё раз» Kommo не трогает (без вебхука — 409 словами); отказ — снова в работу."""
        monkeypatch.setattr(outreach_cfg, "LEAD_WEBHOOK_URL", "")
        reply_id = await _lead(session, monkeypatch)
        await client.post(f"/api/replies/{reply_id}/lead", headers=bearer(admin_token))
        row = await session.scalar(select(LeadKommoModel))
        assert row is not None
        row.state, row.kommo_lead_id = "done", 9341
        await session.commit()
        again = await client.post(f"/api/replies/{reply_id}/lead/send", headers=bearer(admin_token))
        assert again.status_code == 409
        assert "сделка №9341" in again.json()["detail"]
        assert kommo_queue == [row.id]
        row.state, row.kommo_lead_id, row.last_error = "failed", None, "Kommo: отказ ключа"
        await session.commit()
        again = await client.post(f"/api/replies/{reply_id}/lead/send", headers=bearer(admin_token))
        assert again.status_code == 200, again.text
        assert again.json()["kommo"] == "queued"
        assert again.json()["job_id"] == ""
        assert kommo_queue == [row.id, row.id]
        await session.refresh(row)
        assert row.state == "pending"

    async def test_tag_off_keeps_old_path(
        self,
        client: AsyncClient,
        admin_token: str,
        session: AsyncSession,
        kommo_queue: _Queued,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Тег не задан — «взять» как раньше: записи нет, в выдаче переписки пусто."""
        monkeypatch.setattr(outreach_cfg, "LEAD_KOMMO_TAG", "")
        monkeypatch.setattr(outreach_cfg, "LEAD_WEBHOOK_URL", "")
        reply_id = await _lead(session, monkeypatch)
        taken = await client.post(f"/api/replies/{reply_id}/lead", headers=bearer(admin_token))
        assert taken.json()["kommo"] is None
        assert kommo_queue == []
        reply = await session.get(ReplyModel, reply_id)
        assert reply is not None
        view = await client.get(f"/api/threads/{reply.thread_id}", headers=bearer(admin_token))
        assert view.json()["lead_kommo"] is None


# --- ревизия ---------------------------------------------------------------------------------


def _table(connection: Connection) -> bool:
    found = connection.execute(text("SELECT to_regclass('lead_kommo') IS NOT NULL"))
    return bool(found.scalar())


def _down_and_up(connection: Connection) -> tuple[bool, bool]:
    """Ревизия вниз и вверх на соединении теста: иначе файл ревизии впервые исполнился бы на
    выкатке."""
    migration = load_migration(REVISION)
    with Operations.context(MigrationContext.configure(connection)):
        migration.downgrade()
        down = _table(connection)
        migration.upgrade()
    return down, _table(connection)


async def test_the_revision_goes_down_and_up(session: AsyncSession) -> None:
    connection = await session.connection()
    assert await connection.run_sync(_down_and_up) == (False, True)
