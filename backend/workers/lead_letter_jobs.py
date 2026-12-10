"""Проход писем лиду рекламодателя без человека — проводка (`letters/lead_letter_send.py`).

Идёт в процессе разбора (`workers/reaper.py`) своим циклом, как вид ответа. Своя у прохода только
проводка: база, почта и рубильники (`OUTREACH_ADVERTISER_CLARIFY`, `OUTREACH_ADVERTISER_REMINDER`,
`OUTREACH_ADVERTISER_EMPTY_ASK`). Все выключены — цикл в базу не ходит; строк, которые ведут лида
или чьё письмо не дошло, нет — почты проход не собирает.

**Все рубильники выключены — строки всё равно снимаются** (`release_pass`): лид, которому писала
система, снова ждёт человека, а не висит припаркованным, пока рубильник не включат. Снимает их проход
разбора мёртвых (`reaper.sweep`) своей сессией: один вопрос к базе — есть ли такие строки, — и только
снятие (`lead_letter_send.release_off`), без писем и без почты. Своим циклом это не идёт, как и
возврат писем с отказом DNS: ради одного вопроса к базе свой движок раз в минуту не нужен — разбор и
так ходит в базу каждую минуту, а выключенный цикл писем лиду базы не трогает вовсе.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.config import lead_letters as cfg
from backend.config import storage
from backend.features.letters import lead_letter_send
from backend.features.letters.lead_letter_send import Passed
from backend.features.letters.transport_factory import Transports, in_use
from backend.features.replies.lead_park import State

logger = logging.getLogger(__name__)


async def _anything(session: AsyncSession) -> bool:
    """Есть ли проходу работа: строка ещё ведёт лида или её ушедшее письмо не дошло
    (`lead_letter_send.in_work`). Дешёвый вопрос до почты."""
    found = await session.scalar(select(exists().where(lead_letter_send.in_work())))
    return bool(found)


def _told(passed: Passed) -> None:
    """Строка журнала — только если строки сдвинулись: ждущие срока или окна журнал каждую минуту
    не пишут."""
    moved = passed.moved
    if moved:
        logger.info(
            "письма лиду: заведено %s, ушло %s, снято %s, остановлено %s, истекло %s",
            moved[State.LETTER],
            moved[State.SENT],
            moved[State.CANCELLED],
            moved[State.STOPPED],
            moved[State.EXPIRED],
        )
    if passed.delivered:
        logger.debug("письма лиду: письма — %s", passed.delivered)


async def run_pass() -> None:
    """Один проход: строки писем лиду — от срока до письма, от письма до конца."""
    if not lead_letter_send.kinds(on=True):
        return
    engine = create_async_engine(storage.DSN)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with factory() as session:
            if not await _anything(session):
                return
        async with factory() as session, in_use(Transports()) as transports:
            passed = await lead_letter_send.run(
                session, transports, now=datetime.now(UTC), limit=cfg.BATCH
            )
        _told(passed)
    finally:
        await engine.dispose()


async def release_pass(factory: async_sessionmaker[AsyncSession]) -> None:
    """Все рубильники выключены: строки, которые ещё ведут лида или чьё письмо не дошло, — снять
    (`release_off`), без писем и без почты. Сессия — из фабрики разбора мёртвых; строк нет — один
    вопрос к базе."""
    async with factory() as session:
        if not await _anything(session):
            return
        passed = await lead_letter_send.release_off(session, now=datetime.now(UTC), limit=cfg.BATCH)
    _told(passed)
