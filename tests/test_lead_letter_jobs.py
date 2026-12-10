"""Проход писем лиду рекламодателя без человека — проводка (`workers/lead_letter_jobs.py`, 02.12.2026).

Проверяется: оба рубильника выключены — цикл не трогает ни базы, ни почты, а строки снимает разбор
мёртвых: снимать нечего — один вопрос к базе, ни снятия, ни почты; строка таймера ещё ведёт лида —
строка снята без почты, метка снята, и лид снова ждёт человека; рубильник включён — снятие в разборе
не идёт, его делает проход. Строки есть и рубильник включён — проход идёт своей сессией, итог —
строкой журнала, движок закрывается; строк нет — почты он не собирает. Проход работает в транзакции
теста, минута прохода — понедельник, день; правила прохода — в `tests/test_lead_letter_send.py`.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from datetime import datetime, tzinfo

import pytest
from backend.config import lead_letters as lead_letters_cfg
from backend.features.core.domain import MessageStatus
from backend.features.letters import lead_letter_send
from backend.features.letters.chain import CLARIFY_STEP
from backend.features.letters.lead_letter_send import BOUNCED, SWITCHED_OFF
from backend.features.outreach.thread_state import ThreadState
from backend.features.replies.lead_park import Kind, State
from backend.workers import lead_letter_jobs, reaper
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from tests.test_lead_letter_send import LATER, Lead, legal, letters, parked, run, state
from tests.test_lead_redirect import Recording

__all__ = ["legal"]  # фикстура письма — отсюда её видит pytest


class _Engine:
    """Движок прохода: в тесте его заменяет соединение теста, проверяется только закрытие."""

    def __init__(self) -> None:
        self.disposed = False

    async def dispose(self) -> None:
        self.disposed = True


class _Frozen(datetime):
    """Минута прохода — понедельник, день: окно получателя открыто."""

    @classmethod
    def now(cls, tz: tzinfo | None = None) -> datetime:  # type: ignore[override]
        return LATER


@pytest.fixture
def own_engine(monkeypatch: pytest.MonkeyPatch, session: AsyncSession) -> _Engine:
    """Свой движок прохода — заглушка, сессия прохода — на соединении теста; минута прохода —
    `LATER`. Своё имя, а не `engine`: так зовётся движок базы тестов, на нём стоит `session`."""
    stub = _Engine()
    monkeypatch.setattr(lead_letter_jobs, "create_async_engine", lambda _dsn: stub)
    monkeypatch.setattr(
        lead_letter_jobs,
        "async_sessionmaker",
        lambda _engine, **_kw: async_sessionmaker(bind=session.bind, expire_on_commit=False),
    )
    monkeypatch.setattr(lead_letter_jobs, "datetime", _Frozen)
    return stub


def _mail(monkeypatch: pytest.MonkeyPatch) -> list[Recording]:
    """Почта прохода — с записью; в списке — каждая собранная."""
    built: list[Recording] = []

    def build() -> Recording:
        transport = Recording()
        built.append(transport)
        return transport

    monkeypatch.setattr(lead_letter_jobs, "Transports", build)
    return built


@pytest.fixture
def asked(session: AsyncSession) -> Iterator[list[str]]:
    """Запросы, которые проход задал базе, — по соединению теста, на котором идёт и проход."""
    seen: list[str] = []

    def record(*args: object) -> None:
        seen.append(str(args[2]))  # (соединение, курсор, запрос, …)

    connection = session.bind.sync_connection  # type: ignore[union-attr]
    event.listen(connection, "before_cursor_execute", record)
    yield seen
    event.remove(connection, "before_cursor_execute", record)


def _switched_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lead_letters_cfg, "CLARIFY_ENABLED", False)
    monkeypatch.setattr(lead_letters_cfg, "REMINDER_ENABLED", False)
    monkeypatch.setattr(lead_letters_cfg, "EMPTY_ASK_ENABLED", False)


@pytest.fixture
def sweeping(session: AsyncSession) -> async_sessionmaker[AsyncSession]:
    """Фабрика сессий разбора мёртвых — на соединении теста."""
    return async_sessionmaker(bind=session.bind, expire_on_commit=False)


async def test_switched_off_loops_touch_neither_the_base_nor_the_mail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Все рубильники выключены — цикл писем лиду в базу не ходит: снятие строк — у разбора."""
    _switched_off(monkeypatch)

    def no_base(_dsn: str) -> None:
        raise AssertionError("цикл писем лиду пошёл в базу при выключенных рубильниках")

    def no_pass() -> None:
        raise AssertionError("цикл разбора пошёл в проход при выключенных рубильниках")

    monkeypatch.setattr(lead_letter_jobs, "create_async_engine", no_base)
    built = _mail(monkeypatch)

    await lead_letter_jobs.run_pass()
    monkeypatch.setattr(lead_letter_jobs, "run_pass", no_pass)
    await reaper.lead_letters()

    assert built == []


async def test_the_empty_ask_switch_alone_runs_the_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    """Включён один переспрос пустого ответа (10.12.2026) — цикл писем лиду идёт: иначе заведённый
    переспрос так и ждал бы в очереди."""
    _switched_off(monkeypatch)
    monkeypatch.setattr(lead_letters_cfg, "EMPTY_ASK_ENABLED", True)
    ran: list[bool] = []

    async def pass_ran() -> None:
        ran.append(True)

    monkeypatch.setattr(lead_letter_jobs, "run_pass", pass_ran)
    await reaper.lead_letters()

    assert ran == [True]


async def test_switched_off_without_rows_the_sweep_asks_the_base_once(
    sweeping: async_sessionmaker[AsyncSession],
    asked: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Снимать нечего — один вопрос к базе, ни снятия, ни почты."""
    _switched_off(monkeypatch)

    async def no_release(*_args: object, **_kwargs: object) -> None:
        raise AssertionError(
            "снятие пошло дальше дешёвого вопроса — строк, которые ведут лида, нет"
        )

    monkeypatch.setattr(lead_letter_send, "release_off", no_release)
    built = _mail(monkeypatch)

    await reaper._release_lead_letters(sweeping)

    assert len(asked) == 1
    assert asked[0].lstrip().startswith("SELECT EXISTS")
    assert built == []


@pytest.mark.usefixtures("legal")
async def test_switched_off_the_sweep_releases_an_active_timer_without_mail(
    sweeping: async_sessionmaker[AsyncSession],
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Оба рубильника выключили, а лид на таймере: строку снимает разбор мёртвых без почты — лид
    снова ждёт человека, а не висит припаркованным, пока рубильник не включат."""
    lead = await parked(session, Kind.TIMER)
    _switched_off(monkeypatch)
    built = _mail(monkeypatch)

    with caplog.at_level(logging.INFO, logger=lead_letter_jobs.__name__):
        await reaper._release_lead_letters(sweeping)

    assert built == []
    await session.refresh(lead.row)
    assert (lead.row.state, lead.row.reason) == (State.CANCELLED, SWITCHED_OFF)
    await session.refresh(lead.reply)
    assert (lead.reply.reviewed_at, lead.reply.decision) == (None, None)
    assert await state(session, lead.thread) is ThreadState.LEAD
    said = "письма лиду: заведено 0, ушло 0, снято 1, остановлено 0, истекло 0"
    assert said in caplog.text


async def _bounced_clarification(session: AsyncSession) -> Lead:
    """Уточнение ушло — строка кончилась, других строк нет, — а отказ доставки пришёл потом."""
    lead = await parked(session, Kind.CLARIFY)
    await run(session, now=LATER)
    [letter] = await letters(session, CLARIFY_STEP)
    letter.status = MessageStatus.BOUNCED
    await session.commit()
    return lead


@pytest.mark.usefixtures("legal")
async def test_a_bounce_after_a_sent_clarification_is_the_pass_work(
    own_engine: _Engine,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Других строк нет, а ушедшее уточнение не дошло: дешёвый вопрос прохода видит и такую строку —
    лид снова ждёт человека, а не висит «уточнили предложение»."""
    lead = await _bounced_clarification(session)
    built = _mail(monkeypatch)

    with caplog.at_level(logging.INFO, logger=lead_letter_jobs.__name__):
        await lead_letter_jobs.run_pass()

    assert len(built) == 1  # проход шёл: рубильник включён
    await session.refresh(lead.row)
    assert (lead.row.state, lead.row.reason) == (State.STOPPED, BOUNCED)
    assert await state(session, lead.thread) is ThreadState.LEAD
    said = "письма лиду: заведено 0, ушло 0, снято 0, остановлено 1, истекло 0"
    assert said in caplog.text


@pytest.mark.usefixtures("legal")
async def test_switched_off_the_sweep_releases_a_sent_clarification_that_bounced(
    sweeping: async_sessionmaker[AsyncSession],
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Уточнение ушло, оба рубильника выключили, а отказ доставки пришёл потом: строку снимает
    разбор мёртвых без почты — лид снова ждёт человека."""
    lead = await _bounced_clarification(session)
    _switched_off(monkeypatch)
    built = _mail(monkeypatch)

    await reaper._release_lead_letters(sweeping)

    assert built == []
    await session.refresh(lead.row)
    assert (lead.row.state, lead.row.reason) == (State.STOPPED, BOUNCED)
    assert await state(session, lead.thread) is ThreadState.LEAD


@pytest.mark.parametrize("switch", ["CLARIFY_ENABLED", "REMINDER_ENABLED", "EMPTY_ASK_ENABLED"])
async def test_with_a_switch_on_the_sweep_leaves_the_rows_to_the_pass(
    monkeypatch: pytest.MonkeyPatch, switch: str
) -> None:
    """Любой рубильник включён — и переспрос пустого ответа тоже (10.12.2026): строки снимает сам
    проход писем, а не разбор."""
    _switched_off(monkeypatch)
    monkeypatch.setattr(lead_letters_cfg, switch, True)

    async def no_release(_factory: object) -> None:
        raise AssertionError("разбор снимает строки при включённом рубильнике — это дело прохода")

    monkeypatch.setattr(lead_letter_jobs, "release_pass", no_release)

    await reaper._release_lead_letters(async_sessionmaker())


async def test_a_falling_release_does_not_fail_the_sweep(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _switched_off(monkeypatch)

    async def falling(_factory: object) -> None:
        raise RuntimeError("база не ответила")

    monkeypatch.setattr(lead_letter_jobs, "release_pass", falling)

    await reaper._release_lead_letters(async_sessionmaker())

    assert "строки писем лиду не сняты" in caplog.text


async def test_without_rows_no_mail_is_built(
    own_engine: _Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(lead_letters_cfg, "CLARIFY_ENABLED", True)
    built = _mail(monkeypatch)

    await lead_letter_jobs.run_pass()

    assert built == []
    assert own_engine.disposed is True


@pytest.mark.usefixtures("legal")
async def test_rows_go_through_the_pass_and_the_result_is_logged(
    own_engine: _Engine,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    await parked(session, Kind.CLARIFY)
    built = _mail(monkeypatch)

    with caplog.at_level(logging.INFO, logger=lead_letter_jobs.__name__):
        await lead_letter_jobs.run_pass()

    [mail] = built
    assert len(mail.seen) == 1
    said = "письма лиду: заведено 1, ушло 1, снято 0, остановлено 0, истекло 0"
    assert said in caplog.text
    assert own_engine.disposed is True
