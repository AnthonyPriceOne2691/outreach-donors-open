"""Ревью стыков передачи лида (D1–D4): то, что прежние тесты не держали.

Kommo — `KommoFixture` и её подклассы, Telegram — `SalesBot` поверх `httpx.MockTransport`,
тревоги — список (оснастка `test_sales_handoff.py`). Гибель задачи посреди работы (выкатка,
нехватка памяти) — исключение вне `Exception`: так её видит код изнутри, ни одна ветка
`except Exception` его не ловит. Задача, умершая так, теряет всё незакоммиченное: её сессия —
своя точка сохранения на соединении теста (`create_savepoint`), и закрытие откатывает её.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta

import httpx
import pytest
from backend.config import sales as cfg
from backend.features.sales import handoff
from backend.features.sales.kommo import CreatedLead, KommoFixture, KommoUnavailableError, NewLead
from backend.features.sales.models import HandoffKommo, HandoffTelegram
from backend.features.sales.telegram import SalesBot, TelegramError
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from tests.test_sales_handoff import (
    AGAIN,
    NOW,
    Alerts,
    LostAnswerKommo,
    alerts,
    api,
    deps,
    hand_off,
    http,
    reread,
    sent,
)
from tests.test_sales_handoff_rows import Dialog, answer, sales_dialog
from tests.test_sales_switch import sales_switched_on
from tests.test_sales_telegram import PERSONAL, TOKEN, Recorder, ok, refused

__all__ = ["alerts", "api", "http", "sales_switched_on"]  # оснастка передачи; продажи включены


class _Killed(BaseException):
    """Процесс задачи убит посреди работы — `except Exception` этого не ловит."""


def _job_sessions(session: AsyncSession) -> async_sessionmaker[AsyncSession]:
    """Сессии задач — своими точками сохранения: незакоммиченное умирает с задачей."""
    return async_sessionmaker(
        bind=session.bind, expire_on_commit=False, join_transaction_mode="create_savepoint"
    )


class _DiesOnTheNote(KommoFixture):
    """Сделку Kommo завёл, а задача умирает на примечании."""

    dying = True

    async def add_note(self, lead_id: int, text: str) -> int:
        if self.dying:
            raise _Killed
        return await super().add_note(lead_id, text)


class _DiesInsideTheDeal(KommoFixture):
    """Kommo сделку завёл, а ответа задача не дождалась: умерла посреди записи."""

    dying = True
    offline = False
    writes = 0

    async def create_complex_lead(self, lead: NewLead) -> CreatedLead:
        if self.offline:
            raise KommoUnavailableError("нет соединения до отправки запроса")
        self.writes += 1
        made = await super().create_complex_lead(lead)
        if self.dying:
            raise _Killed
        return made


# --- D1: одна сделка на диалог и после гибели задачи ---------------------------------------


async def test_deal_number_outlives_a_job_killed_before_its_note(
    session: AsyncSession, http: httpx.AsyncClient, alerts: Alerts
) -> None:
    """Номер сделки коммитится сразу после ответа Kommo: задача, умершая на следующем
    запросе, его не теряет, и следующая пишет примечание к той же сделке. Мутант «номер
    не коммитится до следующего запроса» прежние тесты проходил зелёным: их сбои ловит
    `except Exception`, и снятие захвата коммитило номер заодно."""
    dialog = await sales_dialog(session)
    row = await handoff.start(session, dialog.thread.id, enqueue=lambda _id: None, now=lambda: NOW)
    kommo = _DiesOnTheNote()
    jobs = _job_sessions(session)
    async with jobs() as dying:
        with pytest.raises(_Killed):
            await handoff.process(dying, row.id, deps(http, alerts, kommo))
    kommo.dying = False
    stale = NOW + timedelta(seconds=cfg.HANDOFF_CLAIM_SEC + 1)

    async with jobs() as next_job:
        await handoff.process(next_job, row.id, deps(http, alerts, kommo, at=stale))

    assert list(kommo.leads) == [9301], "вторая сделка после гибели задачи"
    assert len(kommo.leads[9301].notes) == 1
    row = await reread(session, row.id)
    assert (row.kommo, row.kommo_lead_id) == (HandoffKommo.DONE, 9301)


@pytest.mark.parametrize("after_retry", [False, True], ids=["первая запись", "после отказа связи"])
async def test_job_killed_inside_the_deal_write_makes_no_second_deal(
    session: AsyncSession, http: httpx.AsyncClient, alerts: Alerts, after_retry: bool
) -> None:
    """Остановка после создания сделки оставляет одну сделку и одну тревогу о проверке."""
    dialog = await sales_dialog(session)
    row = await handoff.start(session, dialog.thread.id, enqueue=lambda _id: None, now=lambda: NOW)
    kommo = _DiesInsideTheDeal()
    moment = NOW
    if after_retry:
        kommo.offline = True
        await handoff.process(session, row.id, deps(http, alerts, kommo))
        row = await reread(session, row.id)
        assert row.kommo is HandoffKommo.RETRY
        assert row.telegram is HandoffTelegram.SENT
        assert not kommo.leads
        moment += timedelta(seconds=cfg.HANDOFF_RETRY_SEC + 1)
        assert await handoff.due(session, now=moment) == [row.id]
        kommo.offline = False

    jobs = _job_sessions(session)
    async with jobs() as dying:
        with pytest.raises(_Killed):
            await handoff.process(dying, row.id, deps(http, alerts, kommo, at=moment))
    kommo.dying = False
    row = await reread(session, row.id)
    assert row.kommo is HandoffKommo.UNCONFIRMED
    assert row.kommo_lead_id is None
    assert kommo.writes == 1
    assert not any("проверить в Kommo" in text for text in alerts)
    stale = moment + timedelta(seconds=max(cfg.HANDOFF_CLAIM_SEC, cfg.HANDOFF_RETRY_SEC) + 1)
    assert await handoff.due(session, now=stale) == [row.id]

    async with jobs() as next_job:
        await handoff.process(next_job, row.id, deps(http, alerts, kommo, at=stale))

    assert len(kommo.leads) == 1, "повтор после гибели посреди записи завёл вторую сделку"
    assert sum("проверить в Kommo" in text for text in alerts) == 1
    later = stale + timedelta(seconds=cfg.HANDOFF_RETRY_SEC + 1)
    assert await handoff.due(session, now=later) == []
    async with jobs() as duplicate:
        await handoff.process(duplicate, row.id, deps(http, alerts, kommo, at=later))
    row = await reread(session, row.id)
    assert row.kommo is HandoffKommo.UNCONFIRMED
    assert row.kommo_lead_id is None
    assert kommo.writes == 1
    assert sum("проверить в Kommo" in text for text in alerts) == 1


async def test_retry_survives_job_killed_on_telegram_after_connection_refusal(
    session: AsyncSession,
    http: httpx.AsyncClient,
    alerts: Alerts,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Связи до отправки не было. Остановка на Telegram сохраняет безопасный повтор."""

    async def killed_send(*_args: object, **_kwargs: object) -> None:
        raise _Killed

    dialog = await sales_dialog(session)
    row = await handoff.start(session, dialog.thread.id, enqueue=lambda _id: None, now=lambda: NOW)
    kommo = _DiesInsideTheDeal()
    kommo.offline = True
    kommo.dying = False
    jobs = _job_sessions(session)
    with monkeypatch.context() as patch:
        patch.setattr(SalesBot, "send", killed_send)
        async with jobs() as dying:
            with pytest.raises(_Killed):
                await handoff.process(dying, row.id, deps(http, alerts, kommo))

    row = await reread(session, row.id)
    assert row.kommo is HandoffKommo.RETRY
    assert row.kommo_lead_id is None
    assert kommo.writes == 0
    assert not kommo.leads
    assert not any("проверить в Kommo" in text for text in alerts)

    kommo.offline = False
    stale = NOW + timedelta(seconds=max(cfg.HANDOFF_CLAIM_SEC, cfg.HANDOFF_RETRY_SEC) + 1)
    assert await handoff.due(session, now=stale) == [row.id]
    async with jobs() as next_job:
        await handoff.process(next_job, row.id, deps(http, alerts, kommo, at=stale))

    row = await reread(session, row.id)
    assert row.kommo is HandoffKommo.DONE
    assert row.telegram is HandoffTelegram.SENT
    assert row.kommo_lead_id is not None
    assert list(kommo.leads) == [row.kommo_lead_id]
    assert kommo.writes == 1
    assert not any("проверить в Kommo" in text for text in alerts)
    later = stale + timedelta(seconds=cfg.HANDOFF_RETRY_SEC + 1)
    assert await handoff.due(session, now=later) == []


# --- D2: срок прохода и постановка задачи ------------------------------------------------


async def test_start_commits_the_row_before_the_job_is_queued(session: AsyncSession) -> None:
    """Задача, взятая воркером до коммита, строки передачи не увидит и кончится постоянным
    «передачи нет»: `start` ставит её только после коммита строки и срока прохода."""
    dialog = await sales_dialog(session)
    queued: list[tuple[int, bool]] = []

    def enqueue(handoff_id: int) -> None:
        queued.append((handoff_id, session.in_transaction()))

    row = await handoff.start(session, dialog.thread.id, enqueue=enqueue, now=lambda: NOW)

    assert queued == [(row.id, False)], "задача поставлена до коммита строки"
    assert row.due_at == NOW + timedelta(seconds=cfg.HANDOFF_RETRY_SEC)


async def test_queue_refusal_of_any_kind_after_the_row_is_left_to_the_pass(
    session: AsyncSession, caplog: pytest.LogCaptureFixture
) -> None:
    """Строка закоммичена — передачу доведёт проход повторов, чем бы ни отказала очередь
    (не только `RedisError`: адрес Redis не разобран, ошибка клиента очереди). Отказ
    постановки — строка в журнал, а не исключение вызывающему: иначе разбор ответа счёл бы,
    что передачи нет, и ответ ждал бы человека при живой передаче (ревью стыков, B5)."""
    dialog = await sales_dialog(session)

    def refuse(_handoff_id: int) -> None:
        raise ValueError("адрес очереди не разобран")

    with caplog.at_level(logging.ERROR, logger="backend.features.sales.handoff"):
        row = await handoff.start(session, dialog.thread.id, enqueue=refuse, now=lambda: NOW)

    [record] = [r for r in caplog.records if "задача передачи лида не поставлена" in r.message]
    assert getattr(record, "error", None) == "ValueError: адрес очереди не разобран"
    later = NOW + timedelta(seconds=cfg.HANDOFF_RETRY_SEC + 7)
    assert await handoff.due(session, now=later) == [row.id]


# --- D3: токен бота — и в непечатном виде не роняет передачу ----------------------------------


async def test_bot_token_with_a_control_character_is_undelivered_in_words(
    session: AsyncSession,
    http: httpx.AsyncClient,
    api: Recorder,
    alerts: Alerts,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Табуляция в токене бота (склейка при копировании): адрес Bot API не собрать, и httpx
    бросает `InvalidURL` — не `HTTPError`. Раньше он пролетал мимо отказов бота: задача
    падала, проход повторов ставил её снова каждые несколько минут, а ни «не доставлено»,
    ни тревоги не было. Теперь — отказ словами без токена и тревога эксплуатации."""
    broken = f"{TOKEN[:10]}\t{TOKEN[10:]}"
    monkeypatch.setattr(cfg, "TELEGRAM_BOT_TOKEN", broken)
    dialog = await sales_dialog(session)

    row = await hand_off(session, dialog, deps(http, alerts, KommoFixture()))

    assert row.telegram is HandoffTelegram.UNDELIVERED
    assert row.last_error is not None
    assert "SALES_TELEGRAM_BOT_TOKEN" in row.last_error
    assert TOKEN[10:] not in row.last_error, "токен в тексте ошибки"
    assert api.seen == [], "запроса с таким адресом не было"
    [alert] = alerts
    assert "не доставлено" in alert
    assert TOKEN[10:] not in alert
    with pytest.raises(TelegramError) as caught:
        await SalesBot(http).send(PERSONAL, "проверка")
    assert caught.value.permanent is True, "повтор такой адрес не соберёт"
    assert "попытк" not in str(caught.value), "без трёх попыток впустую"


# --- D4: гонка ответа и идущей задачи ----------------------------------------------------------


def _redis_down(_handoff_id: int) -> None:
    raise RedisConnectionError("очередь не отвечает")


class _AnsweredDuringTheNote(KommoFixture):
    """Пока задача пишет примечание, лид отвечает ещё раз — а очередь в эту минуту лежит:
    триггер своей сессией заводит работу, но задачу поставить не может."""

    def __init__(self, session: AsyncSession, dialog: Dialog) -> None:
        super().__init__()
        self._session = session
        self._dialog: Dialog | None = dialog

    async def add_note(self, lead_id: int, text: str) -> int:
        noted = await super().add_note(lead_id, text)
        dialog, self._dialog = self._dialog, None
        if dialog is not None:
            moment = NOW + timedelta(minutes=2)
            factory = async_sessionmaker(bind=self._session.bind, expire_on_commit=False)
            async with factory() as trigger:
                await answer(trigger, dialog.thread, dialog.message, "Созвон в четверг?", at=moment)
                await handoff.start(
                    trigger, dialog.thread.id, enqueue=_redis_down, now=lambda: moment
                )
        return noted


async def test_answer_during_a_job_while_the_queue_is_down_is_noted_without_another_answer(
    session: AsyncSession, http: httpx.AsyncClient, api: Recorder, alerts: Alerts
) -> None:
    """«Два отказа разом» (находка 5.3): ответ пришёл во время задачи, а очередь лежала —
    итог идущей задачи затирал срок прохода, и ответ ждал следующего ответа лида. Теперь
    задача сама видит ответ новее того, с которым начала, и оставляет срок: проход возьмёт
    передачу, примечание ляжет к той же сделке, а телемаркетолог получит о новом письме
    одно сообщение «Лид написал снова» — не второй «Новый лид»."""
    dialog = await sales_dialog(session)
    row = await handoff.start(session, dialog.thread.id, enqueue=lambda _id: None, now=lambda: NOW)
    kommo = _AnsweredDuringTheNote(session, dialog)

    await handoff.process(session, row.id, deps(http, alerts, kommo))

    later = NOW + timedelta(seconds=cfg.HANDOFF_RETRY_SEC + 1)
    assert await handoff.due(session, now=later) == [row.id], "ответ ждал бы следующего ответа"
    await handoff.process(session, row.id, deps(http, alerts, kommo, at=later))
    notes = list(kommo.leads[9301].notes.values())
    assert len(notes) == 2
    assert "четверг" in notes[1]
    assert list(kommo.leads) == [9301]
    texts = [text for _, text in sent(api)]
    assert len(texts) == 4, "о новом письме — одно сообщение, лично и копией"
    assert texts[2].startswith("Лид написал снова\nЭмейл Рассылка\n"), "не второй «Новый лид»"
    row = await reread(session, row.id)
    assert (row.kommo, row.due_at) == (HandoffKommo.DONE, None)


async def _overlapping_passes(
    session: AsyncSession, due: datetime, handoff_id: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Второй проход входит до коммита первого. Проверяем и SQL захвата строки."""
    connection = (await session.connection()).sync_connection
    statements: list[str] = []
    commit = session.commit
    overlap: list[int] = []

    def recorded(
        _conn: object,
        _cursor: object,
        statement: str,
        _parameters: object,
        _context: object,
        _many: bool,
    ) -> None:
        statements.append(" ".join(statement.upper().split()))

    async def commit_after_other_pass() -> None:
        assert session.in_transaction()
        assert any("FOR UPDATE SKIP LOCKED" in sql for sql in statements)
        async with _job_sessions(session)() as other:
            assert await handoff.message_due(other, now=due) == []
            assert await handoff.due(other, now=due) == []
        overlap.append(handoff_id)
        await commit()

    event.listen(connection, "before_cursor_execute", recorded)
    try:
        with monkeypatch.context() as patch:
            patch.setattr(session, "commit", commit_after_other_pass)
            assert await handoff.message_due(session, now=due) == [handoff_id]
    finally:
        event.remove(connection, "before_cursor_execute", recorded)
    assert overlap == [handoff_id]
    assert await handoff.message_due(session, now=due) == []


@pytest.mark.parametrize("case", ["restore", "two_passes", "delivered", "disabled"])
async def test_new_answer_after_final_refusal_survives_queue_failure(
    session: AsyncSession,
    http: httpx.AsyncClient,
    api: Recorder,
    alerts: Alerts,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    """После окончательного отказа новый ответ получает одну попытку без второй сделки."""
    monkeypatch.setattr(cfg, "TELEGRAM_GROUP_COPY", False)
    dialog = await sales_dialog(session)
    kommo = LostAnswerKommo(lands=True)
    work = deps(http, alerts, kommo)
    row = await hand_off(session, dialog, work)
    assert row.kommo is HandoffKommo.UNCONFIRMED
    assert row.telegram is HandoffTelegram.SENT
    assert row.told_reply_id == dialog.reply.id
    assert [chat for chat, _ in sent(api)] == [PERSONAL]

    await answer(session, dialog.thread, dialog.message, "Уточню время.", at=NOW)
    api.answers = [refused(403, "Forbidden: bot was blocked by the user")]
    row = await hand_off(session, dialog, work)
    assert row.telegram is HandoffTelegram.UNDELIVERED
    assert row.told_reply_id == dialog.reply.id
    assert row.telegram_due_at is None
    assert row.due_at is None
    assert await handoff.message_due(session, now=NOW) == []

    moment = NOW + timedelta(minutes=1)
    latest = await answer(session, dialog.thread, dialog.message, "Завтра удобно.", at=moment)
    api.answers = [ok()]
    before = len(api.seen)
    row = await handoff.start(session, dialog.thread.id, enqueue=_redis_down, now=lambda: moment)
    due = moment + timedelta(seconds=cfg.HANDOFF_RETRY_SEC)
    assert (await reread(session, row.id)).due_at == due
    assert await handoff.message_due(session, now=moment) == []
    assert await handoff.due(session, now=due) == []
    recovered = deps(http, alerts, kommo, at=due)

    if case == "disabled":
        with monkeypatch.context() as patch:
            patch.setattr(cfg, "ENABLED", False)
            assert await handoff.message_due(session, now=due) == []
            assert await handoff.due(session, now=due) == []
            await handoff.process(session, row.id, recovered, kommo=False)
            assert len(api.seen) == before
            assert (await reread(session, row.id)).due_at == due

    if case == "delivered":
        await handoff.process(session, row.id, recovered)
        assert await handoff.message_due(session, now=due) == []
    else:
        if case == "two_passes":
            await _overlapping_passes(session, due, row.id, monkeypatch)
        else:
            assert await handoff.message_due(session, now=due) == [row.id]
        await handoff.process(session, row.id, recovered, kommo=False)

    # Даже запоздавшая копия задачи не отправляет сообщение повторно.
    await handoff.process(session, row.id, recovered, kommo=False)
    row = await reread(session, row.id)
    assert (row.telegram, row.told_reply_id) == (HandoffTelegram.SENT, latest.id)
    assert (row.due_at, row.telegram_due_at) == (None, None)
    assert row.kommo is HandoffKommo.UNCONFIRMED
    assert row.kommo_lead_id is None
    assert kommo.writes == 1
    assert len(kommo.leads) == 1
    [(chat, text)] = sent(api)[before:]
    assert chat == PERSONAL
    assert text.startswith(AGAIN)
    later = due + timedelta(seconds=cfg.HANDOFF_RETRY_SEC + 1)
    assert await handoff.message_due(session, now=later) == []
    assert await handoff.due(session, now=later) == []
