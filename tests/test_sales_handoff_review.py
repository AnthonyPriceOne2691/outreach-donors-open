"""№2610. Ручная сверка двенадцати лидов на синтетической базе продаж.

Одиннадцать лидов с передачами и один со сбоем запуска. Восемь личных
сообщений приняты, два не доставлены, одно ждёт отправки, одно не начато.
У первого лида три передачи разных диалогов. Повтор групповой копии у
второго лида не изменяет результат личного сообщения.

Недельный отчёт считает передачи по созданию, недоставки по обновлению.
Текущий обзор сохраняет и недоставку, оставшуюся с предыдущей недели.
"""

from __future__ import annotations

import runpy
import sys
from collections import Counter
from datetime import UTC, datetime, timedelta

import pytest
from backend.features.core.domain import ReplyKind, Stage
from backend.features.core.models.outreach import CampaignModel, ReplyModel, ThreadModel
from backend.features.sales import handoff_review, hypotheses, weekly_counts
from backend.features.sales.funnel import Period
from backend.features.sales.models import (
    HandoffKommo,
    HandoffTelegram,
    SalesHandoffModel,
    SalesLeadModel,
    SalesThreadModel,
)
from backend.shared.database import base
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import (
    AsyncConnection,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from tests import test_sales_send_world as w

WEEK = datetime(2026, 12, 28, tzinfo=UTC)
BEFORE = WEEK - timedelta(minutes=1)
NOW = datetime(2027, 1, 1, 9, tzinfo=UTC)
LATER = NOW + timedelta(minutes=5)
ANSWER = datetime(2026, 12, 30, 23, tzinfo=UTC)


async def _thread(session: AsyncSession, campaign: CampaignModel, domain: int) -> ThreadModel:
    thread = ThreadModel(domain_id=domain, campaign_id=campaign.id)
    session.add(thread)
    await session.flush()
    return thread


async def _people(
    session: AsyncSession, campaign: CampaignModel, count: int
) -> list[tuple[SalesLeadModel, ThreadModel]]:
    hypothesis = await hypotheses.add(session, "Handoff review", None)
    people = []
    for number in range(1, count + 1):
        lead = await w.lead(session, hypothesis.id, f"lead{number}@review.example.test")
        thread = await _thread(session, campaign, lead.domain_id)
        session.add(
            SalesThreadModel(
                thread_id=thread.id,
                lead_id=lead.id,
                language="en",
                chain_version="chain-test",
            )
        )
        people.append((lead, thread))
    await session.flush()
    return people


def _reply(thread: ThreadModel, at: datetime, error: str | None) -> ReplyModel:
    data = {"stage": Stage.SALES.value}
    if error is not None:
        data["handoff_error"] = error
    return ReplyModel(
        thread_id=thread.id,
        kind=ReplyKind.HUMAN,
        raw_body="Synthetic reply body",
        model_parse=data,
        created_at=at,
        updated_at=NOW,
    )


def _handoff(
    lead: SalesLeadModel,
    thread: ThreadModel,
    kommo: HandoffKommo,
    telegram: HandoffTelegram,
    *,
    deal: int | None = None,
    due: datetime | None = None,
    created: datetime = WEEK,
    updated: datetime = NOW,
) -> SalesHandoffModel:
    return SalesHandoffModel(
        lead_id=lead.id,
        thread_id=thread.id,
        kommo=kommo,
        telegram=telegram,
        kommo_lead_id=deal,
        telegram_due_at=due,
        created_at=created,
        updated_at=updated,
    )


async def _twelve(session: AsyncSession) -> tuple[list[int], list[int]]:
    campaign = CampaignModel(stage=Stage.SALES, name="Handoff review")
    session.add(campaign)
    await session.flush()
    people = await _people(session, campaign, 12)
    first = people[0][0]
    other = await _thread(session, campaign, first.domain_id)
    # При равном updated_at эта строка проигрывает по меньшему номеру.
    session.add(_handoff(first, other, HandoffKommo.FAILED, HandoffTelegram.PENDING))
    await session.flush()

    sent = HandoffTelegram.SENT
    failed = HandoffTelegram.UNDELIVERED
    done = HandoffKommo.DONE
    current = [
        _handoff(*people[0], done, sent, deal=101),
        _handoff(*people[1], done, sent, deal=102, due=LATER),
        _handoff(*people[2], HandoffKommo.FAILED, sent),
        _handoff(*people[3], HandoffKommo.UNCONFIRMED, sent),
        _handoff(*people[4], HandoffKommo.RETRY, sent),
        _handoff(*people[5], HandoffKommo.OFF, sent),
        _handoff(*people[6], HandoffKommo.PENDING, sent, deal=107),
        _handoff(*people[7], done, sent),
        _handoff(*people[8], done, failed, deal=109, due=LATER, created=BEFORE, updated=WEEK),
        _handoff(*people[9], done, failed, deal=110, created=BEFORE, updated=BEFORE),
        _handoff(*people[10], HandoffKommo.PENDING, HandoffTelegram.PENDING, created=NOW),
    ]
    current[1].last_error = "Telegram, копия в группу: synthetic failure"
    current[9].notified_at = BEFORE - timedelta(days=1)
    current[9].notified_link = "previous-notification"
    session.add_all(current)
    await session.flush()

    # Больший номер и более позднее создание не перекрывают свежее обновление.
    older = await _thread(session, campaign, first.domain_id)
    session.add(
        _handoff(
            first,
            older,
            HandoffKommo.OFF,
            HandoffTelegram.PENDING,
            created=WEEK + timedelta(days=1),
            updated=NOW - timedelta(hours=1),
        )
    )
    session.add_all(
        [
            _reply(people[0][1], BEFORE, "old failure"),
            _reply(people[11][1], BEFORE, "earlier failure"),
            _reply(people[11][1], ANSWER, "synthetic handoff failure"),
            _reply(people[11][1], NOW, None),
        ]
    )
    await session.flush()
    return [lead.id for lead, _ in people], [item.id for item in current]


async def _snapshot(session: AsyncSession) -> list[tuple[object, ...]]:
    result: list[tuple[object, ...]] = []
    for model in (SalesHandoffModel, SalesThreadModel, SalesLeadModel, ReplyModel):
        table = model.__table__
        records = await session.execute(select(table).order_by(*table.primary_key.columns))
        result.extend((table.name, *row) for row in records)
    return result


async def test_twelve_leads_and_independent_channels(session: AsyncSession) -> None:
    leads, handoffs = await _twelve(session)
    found = await handoff_review.rows(session, now=NOW)
    assert [item.lead_id for item in found] == leads
    assert [item.handoff_id for item in found] == [*handoffs, None]
    assert len({item.lead_id for item in found}) == 12
    assert Counter(item.telegram for item in found) == {
        HandoffTelegram.SENT: 8,
        HandoffTelegram.UNDELIVERED: 2,
        HandoffTelegram.PENDING: 1,
        None: 1,
    }
    actual = [(item.kommo_label, item.telegram_label, item.days, item.action) for item in found]
    assert actual == [
        ("дошло", "дошло", 4, "действий не требуется"),
        ("дошло", "дошло", 4, "действий не требуется"),
        ("отказ", "дошло", 4, "разобрать вручную"),
        ("исход неизвестен", "дошло", 4, "проверить сделку"),
        ("ожидает повтора", "дошло", 4, "ждать"),
        ("отключено", "дошло", 4, "действий не требуется"),
        ("ожидает записи", "дошло", 4, "ждать"),
        ("закрыто без номера сделки", "дошло", 4, "действий не требуется"),
        ("дошло", "не доставлено, ожидает повтора", 5, "ждать"),
        ("дошло", "не доставлено", 5, "разобрать вручную"),
        ("ожидает записи", "ожидает отправки", 0, "ждать"),
        ("не начато", "не начато", 2, "разобрать вручную"),
    ]
    assert [item.lead_id for item in found if item.group_retry] == [leads[1]]
    assert found[0].deal_id == 101
    assert found[6].deal_id == 107
    assert found[8].since == BEFORE
    assert found[11].since == ANSWER
    output = handoff_review.render(found)
    assert "Telegram принял сообщение" in output
    assert "дошло (повтор копии в группу)" in output
    assert "Всего лидов — 12" in output
    assert "прочит" not in output.lower()
    for hidden in ("@", "Synthetic reply", "failure", "previous-notification"):
        assert hidden not in output


async def test_week_boundary_and_duplicate_rows(session: AsyncSession) -> None:
    await _twelve(session)
    week = Period(WEEK, WEEK + timedelta(days=7))
    previous = Period(WEEK - timedelta(days=7), WEEK)
    # Девять текущих передач и два дубля созданы на этой неделе.
    assert len(await weekly_counts.handed(session, week)) == 11
    assert len(await weekly_counts.handed(session, previous)) == 2
    # Обе недоставки начались в воскресенье. Одна обновлена ровно в понедельник.
    assert await weekly_counts.undelivered(session, previous) == (1, 0)
    assert await weekly_counts.undelivered(session, week) == (1, 0)
    found = await handoff_review.rows(session, now=NOW)
    assert len(found) == 12
    assert sum(item.telegram is HandoffTelegram.UNDELIVERED for item in found) == 2
    assert sum(item.telegram is HandoffTelegram.SENT for item in found) == 8


async def test_repeated_review_only_selects(session: AsyncSession) -> None:
    await _twelve(session)
    before = await _snapshot(session)
    connection = (await session.connection()).sync_connection
    statements: list[str] = []

    def recorded(_connection: object, _cursor: object, statement: str, *_args: object) -> None:
        statements.append(statement.strip().upper())

    event.listen(connection, "before_cursor_execute", recorded)
    try:
        first = await handoff_review.rows(session, now=NOW)
        second = await handoff_review.rows(session, now=NOW)
    finally:
        event.remove(connection, "before_cursor_execute", recorded)
    assert first == second
    assert statements
    assert all(sql.startswith("SELECT") for sql in statements)
    assert all("FOR UPDATE" not in sql for sql in statements)
    assert not session.new
    assert not session.dirty
    assert not session.deleted
    assert await _snapshot(session) == before


async def test_no_attempt_and_empty_error_are_excluded(session: AsyncSession) -> None:
    campaign = CampaignModel(stage=Stage.SALES, name="No handoff")
    session.add(campaign)
    await session.flush()
    people = await _people(session, campaign, 2)
    session.add_all([_reply(people[0][1], NOW, None), _reply(people[1][1], NOW, "   ")])
    await session.flush()
    assert await handoff_review.rows(session, now=NOW) == []
    with pytest.raises(ValueError, match="часовой пояс"):
        await handoff_review.rows(session, now=NOW.replace(tzinfo=None))


async def test_unknown_deal_and_final_personal_failure(session: AsyncSession) -> None:
    campaign = CampaignModel(stage=Stage.SALES, name="Two failures")
    session.add(campaign)
    await session.flush()
    people = await _people(session, campaign, 1)
    session.add(_handoff(*people[0], HandoffKommo.UNCONFIRMED, HandoffTelegram.UNDELIVERED))
    await session.flush()
    (item,) = await handoff_review.rows(session, now=NOW)
    assert item.action == "проверить сделку и разобрать вручную недоставку"
    assert item.telegram_label == "не доставлено"
    assert item.kommo_label == "исход неизвестен"


async def test_command_uses_fresh_read_only_snapshot(
    session: AsyncSession, capsys: pytest.CaptureFixture[str]
) -> None:
    bind = session.bind
    assert bind is not None
    test_engine = bind.engine if isinstance(bind, AsyncConnection) else bind
    async with AsyncSession(bind=test_engine) as reader:
        assert await handoff_review.command(reader, now=NOW) == 0
        assert not reader.in_transaction()
        first = capsys.readouterr().out
        assert "Всего лидов — 0" in first
        assert await handoff_review.command(reader, now=NOW) == 0
        assert capsys.readouterr().out == first
        assert not reader.in_transaction()


@pytest.mark.parametrize("fail_read", [False, True], ids=["success", "read-error"])
def test_handoff_review_module_entrypoint(
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fail_read: bool,
) -> None:
    """Запуск как python -m с отдельным пулом тестовой базы для своего цикла asyncio."""
    bind = session.bind
    assert bind is not None
    test_engine = bind.engine if isinstance(bind, AsyncConnection) else bind
    engine = create_async_engine(test_engine.url, echo=True)
    events: list[str] = []

    class Reader(AsyncSession):
        async def rollback(self) -> None:
            await super().rollback()
            events.append("rollback")

        async def close(self) -> None:
            await super().close()
            events.append("close")

    @event.listens_for(engine.sync_engine, "engine_disposed")
    def disposed(_engine: object) -> None:
        events.append("dispose")

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def before_query(_conn: object, _cursor: object, sql: str, *_args: object) -> None:
        assert engine.echo is False
        if fail_read and sql.lstrip().upper().startswith("SELECT"):
            raise RuntimeError("synthetic read failure")

    factory = async_sessionmaker(bind=engine, class_=Reader)
    monkeypatch.setattr(base, "SessionFactory", factory)
    monkeypatch.setattr(base, "engine", engine)
    # Модуль уже импортирован для остальных тестов. Запускаем его заново как __main__.
    monkeypatch.delitem(sys.modules, handoff_review.__name__)
    if fail_read:
        with pytest.raises(RuntimeError, match="synthetic read failure"):
            runpy.run_module(handoff_review.__name__, run_name="__main__", alter_sys=True)
        assert capsys.readouterr().out == ""
    else:
        with pytest.raises(SystemExit) as stopped:
            runpy.run_module(handoff_review.__name__, run_name="__main__", alter_sys=True)
        assert stopped.value.code == 0
        output = capsys.readouterr().out
        assert "Telegram принял сообщение" in output
        assert output.endswith("Всего лидов — 0\n")
        assert "SELECT" not in output
    assert engine.echo is False
    assert events == ["rollback", "close", "dispose"]
