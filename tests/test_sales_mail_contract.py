"""Договор моста почты (#211, #216) со стороны настоящего модуля продаж — срез 4.6b.

Мост спрашивает модуль в своей точке сохранения и пропускает от него только отказ словами
почты (`MailRefusalError`); всё другое — поломка модуля: «не подключены» и трасса в журнале.
Поэтому модуль (`sales/mail.py`) ничего не сохраняет внутри ответа. Добивку, которую не
собрать (решение владельца 13.10), модуль не называет «пока нельзя»: текст отдаёт как есть, а
проверка отправки останавливает цепочку отказом словами (`FollowupStoppedError`, наследник
стоп-листа) — без записи о поломке. Подставной модуль и сама точка сохранения —
`test_sales_stage_bridge.py`.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import time, timedelta

import pytest
from backend.config import sales as cfg
from backend.features.core import stages
from backend.features.core.box_rules import SoftSignals
from backend.features.core.domain import Stage
from backend.features.core.models.outreach import MessageModel
from backend.features.core.window import SendWindow
from backend.features.letters import followups
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession
from tests import test_sales_send_world as w
from tests.test_sales_send import FIRST_DUE, _first_sent, _lead_of, _queued

Ask = Callable[[AsyncSession, MessageModel], Awaitable[object]]

#: Каждый вопрос почты модулю продаж — через мост, как его задаёт почта.
ASKS: dict[str, Ask] = {
    "recipient": lambda session, letter: stages.recipient(
        session, letter, Stage.SALES, None, f"Письмо №{letter.id}"
    ),
    "check": stages.check_sales,
    "connected": lambda session, _letter: stages.sales_connected(session),
    "missing": lambda session, _letter: stages.check_connected(session, Stage.SALES, "Пачка"),
    "followup": lambda session, letter: stages.sales_followup(session, letter.thread_id, 1),
    "policy": lambda session, letter: stages.mail_policy(session, Stage.SALES, "Письмо"),
    "answer": lambda session, letter: stages.answer_text(
        session, Stage.SALES, letter.thread_id or 0, "Thanks.", "Ответ"
    ),
}


@pytest.fixture
async def world(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> w.World:
    return await w.world(session, monkeypatch)


@pytest.mark.parametrize("ask", sorted(ASKS))
async def test_module_answers_neither_commit_nor_roll_back(
    session: AsyncSession, world: w.World, ask: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Мутант «модуль сохраняет внутри ответа»: несохранённое почты ушло бы в базу с ним,
    а откат внутри ответа снял бы точку сохранения моста."""
    [letter] = await _queued(session, world)
    seen: list[str] = []
    for name in ("commit", "rollback"):
        monkeypatch.setattr(session, name, _spy(seen, name, getattr(session, name)))

    await ASKS[ask](session, letter)

    assert seen == []


def _spy(seen: list[str], name: str, real: Callable[[], Awaitable[None]]) -> object:
    async def spy() -> None:
        seen.append(name)
        await real()

    return spy


@pytest.mark.usefixtures("world")
async def test_sales_policy_rereads_window_spread_without_commit(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Повторный запрос читает текущий разброс окна и порог жалоб независимо.

    Явный ноль сохраняется после положительного разброса. Снятие точки сохранения
    моста оставляет внешнюю транзакцию открытой.
    """
    await session.flush()
    link = (await session.connection()).sync_connection
    assert link is not None
    outer = session.sync_session.get_transaction()
    assert outer is not None
    commits: list[str] = []
    monkeypatch.setattr(session, "commit", _spy(commits, "session", session.commit))

    def on_commit(_connection: object) -> None:
        commits.append("connection")

    assert stages.sales_registered()
    event.listen(link, "commit", on_commit)
    try:
        for minutes, complaints in ((17, 0.004), (0, 0.004), (0, 0.02), (1440, 0.02)):
            monkeypatch.setattr(cfg, "SEND_SPREAD_MIN", minutes)
            monkeypatch.setattr(cfg, "COMPLAINT_PAUSE", complaints)

            policy = await stages.mail_policy(session, Stage.SALES, "Письмо")

            assert policy is not stages.CURRENT
            assert policy.window is not None
            assert policy.window.spread == timedelta(minutes=minutes)
            assert policy.soft is not None
            assert policy.soft.complaints == complaints
            assert len(commits) == 0
            assert session.sync_session.get_transaction() is outer
            assert outer.is_active
    finally:
        event.remove(link, "commit", on_commit)


#: Запрос, который меняет базу. Точка сохранения моста — не запись: её ставит и снимает мост.
_WRITES = ("INSERT", "UPDATE", "DELETE", "MERGE", "TRUNCATE")


@pytest.mark.parametrize("ask", sorted(ASKS))
async def test_module_answers_write_nothing_to_the_base(
    session: AsyncSession, world: w.World, ask: str
) -> None:
    """Ревью стыков (A1): «внутри ответа ничего не сохраняет» — не только без `commit`. Правка
    строки или новая строка в ответе ушла бы в базу с фиксацией почты, которой о ней не
    сказали. Мутанты «модуль правит лида», «модуль добавляет строку стоп-листа», «модуль
    шлёт UPDATE» — каждый вопрос почты: запрос записи пойман на соединении."""
    [letter] = await _queued(session, world)
    await session.flush()
    link = (await session.connection()).sync_connection
    assert link is not None
    sent: list[str] = []

    def seen(*args: object) -> None:
        sent.append(str(args[2]))

    event.listen(link, "before_cursor_execute", seen)
    try:
        await ASKS[ask](session, letter)
    finally:
        event.remove(link, "before_cursor_execute", seen)

    writes = [sql for sql in sent if sql.lstrip().upper().startswith(_WRITES)]
    assert writes == []
    assert [*session.new, *session.dirty, *session.deleted] == []
    assert any(sql.lstrip().upper().startswith("SELECT") for sql in sent)


@pytest.mark.usefixtures("world")
async def test_sales_policy_without_followup_overrides_is_read_only(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Без отдельных настроек добивок прежний запрос сохраняет политику Продаж.

    При выключенной автоотправке темп первых писем пуст. Наследование предела
    и паузы добивок требует отдельной проверки после расширения интерфейса.
    """
    days = frozenset({1, 3})
    start, end = time(10, 15), time(16, 45)
    monkeypatch.setattr(cfg, "SEND_DAYS", days)
    monkeypatch.setattr(cfg, "SEND_OPENS", start)
    monkeypatch.setattr(cfg, "SEND_CLOSES", end)
    monkeypatch.setattr(cfg, "SEND_SPREAD_MIN", 7)
    monkeypatch.setattr(cfg, "COMPLAINT_PAUSE", 0.007)
    monkeypatch.setattr(cfg, "AUTOSEND", False)

    # Завершаем подготовку синтетических данных до наблюдения за запросом.
    await session.flush()
    link = (await session.connection()).sync_connection
    assert link is not None
    outer = session.sync_session.get_transaction()
    assert outer is not None
    operations: set[str] = set()

    def only_read(*args: object) -> None:
        verb = str(args[2]).split(maxsplit=1)[0].upper()
        if verb not in {"SELECT", "SAVEPOINT", "RELEASE"}:
            pytest.fail(f"При чтении политики обнаружена операция {verb}")
        operations.add(verb)

    assert stages.sales_registered()
    event.listen(link, "before_cursor_execute", only_read)
    try:
        policy = await stages.mail_policy(session, Stage.SALES, "Письмо")
    finally:
        event.remove(link, "before_cursor_execute", only_read)

    assert "SELECT" in operations
    assert session.sync_session.get_transaction() is outer
    assert outer.is_active
    assert [*session.new, *session.dirty, *session.deleted] == []
    assert policy is not stages.CURRENT
    assert policy.window == SendWindow(
        days=days,
        start=start,
        end=end,
        spread=timedelta(minutes=7),
    )
    assert policy.soft == SoftSignals(complaints=0.007)
    assert policy.watch is True
    assert policy.pace is None


async def test_followup_that_cannot_be_built_stops_the_chain_and_is_not_a_module_failure(
    session: AsyncSession, world: w.World, caplog: pytest.LogCaptureFixture
) -> None:
    """Решение владельца 13.10 (F8): имя лида стёрли после первого письма, а сохранённого текста
    у шага нет — добивку не собрать. Раньше срок возвращался на час, каждый час и молча; теперь
    цепочка останавливается, журнал говорит почему — без «ошибки модуля продаж» с трассой (её
    мост пишет о поломке)."""
    source, [first] = await _first_sent(session, world)
    lead = await _lead_of(session, first)
    lead.name = None
    await session.flush()

    with caplog.at_level(logging.INFO):
        report = await followups.send_due(session, transport=source, limit=5, now=FIRST_DUE)

    assert (report.sent, report.postponed, report.stopped) == (0, 0, 1)
    await session.refresh(first)
    assert first.next_action_at is None
    assert "добивку не собрать ни нынешней цепочкой, ни сохранённым прежним текстом" in caplog.text
    assert "подстановка без значения" in caplog.text
    assert "ошибка модуля продаж" not in caplog.text
