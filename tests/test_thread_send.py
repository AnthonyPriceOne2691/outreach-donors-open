"""Общий путь писем переписки, которые уходят без человека (`letters/thread_send.py`, 02.12.2026).

Путь вынесен из переадресации (`letters/redirect_send.py`), и она идёт по нему, как шла: окно
получателя, ящик переписки, снятие письма, когда переписку ведёт человек. Новое — ветка:
`in_reply_to` доходит до почты, и письмо ляжет у собеседника под его ответом; без неё письмо
уходит так же, как уходило письмо на адрес из ответа. И проход строк: сбой одной строки не
останавливает остальные, а упавшая ждёт паузу своего прохода.

Письмо — то, что заводит переадресация (`tests/test_lead_redirect.py`): в субботу оно ждёт рабочих
часов получателя, в понедельник уходит. Почта — запись того, что ей отдали: к провайдерам тест не
ходит.
"""

from __future__ import annotations

from datetime import datetime

import pytest
from backend.features.core.domain import MessageStatus
from backend.features.core.models.outreach import MessageModel, ReplyModel
from backend.features.core.models.redirect import LeadRedirectModel
from backend.features.letters import thread_send
from backend.features.letters.sending import Sending
from backend.features.replies.pipeline import Inbox
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from tests.test_lead_redirect import (
    LATER,
    NEXT_MONDAY,
    PARTNERS,
    SATURDAY,
    WROTE_TO,
    Model,
    Recording,
    another,
    asked,
    legal,
    redirect_letter,
    run,
)
from tests.test_letters_advertisers import NOW

__all__ = ["legal"]  # фикстура письма — отсюда её видит pytest

#: Ящик переписки — тот, с которого ушло первое письмо рекламодателю.
BOX = "max@offers.test"


def on_its_own(session: AsyncSession) -> AsyncSession:
    """Сессия прохода на соединении теста, в своей точке сохранения (`test_letters_autosend.py`):
    на бою у прохода своё соединение, и откат упавшей строки снимает только её несохранённое, а не
    всё, что тест записал до прохода."""
    factory = async_sessionmaker(
        bind=session.bind, expire_on_commit=False, join_transaction_mode="create_savepoint"
    )
    return factory()


async def waiting(session: AsyncSession) -> tuple[MessageModel, ReplyModel]:
    """Письмо переписки в очереди: переадресация завела его в субботу, и оно ждёт понедельника."""
    _, reply = await asked(session)
    await run(session, Model(), now=SATURDAY, transport=Recording())
    letter = await redirect_letter(session)
    assert letter is not None
    assert letter.status is MessageStatus.QUEUED
    return letter, reply


async def attempt(
    session: AsyncSession,
    letter: MessageModel,
    transport: Recording,
    *,
    held: str | None = None,
    in_reply_to: str | None = None,
    now: datetime = NEXT_MONDAY,
) -> str | None:
    """Попытка общего пути — с фиксацией, как у вызывающего (`redirect_send.deliver`)."""
    sending = Sending(session, transport, now=now)
    said = await thread_send.attempt(
        session, sending, letter, now=now, held=held, in_reply_to=in_reply_to
    )
    await session.commit()
    await session.refresh(letter)
    return said


@pytest.mark.usefixtures("legal")
class TestTheLetterGoes:
    async def test_the_branch_reaches_the_mail(self, session: AsyncSession) -> None:
        """Ветка — `Message-ID` ответа собеседника: почта получает его в `In-Reply-To`."""
        letter, reply = await waiting(session)
        transport = Recording()

        said = await attempt(session, letter, transport, in_reply_to=reply.inbound_message_id)

        assert said is None
        assert letter.status is MessageStatus.SENT
        [out] = transport.seen
        assert reply.inbound_message_id == "<in-1@brand.test>"
        assert (out.to, out.from_email, out.in_reply_to) == (PARTNERS, BOX, "<in-1@brand.test>")

    async def test_without_a_branch_it_goes_as_the_redirect_did(
        self, session: AsyncSession
    ) -> None:
        """Без ветки — то же, что у письма на адрес из ответа: тот же ящик, новый адресат, ветки
        нет (`tests/test_lead_redirect.py`)."""
        letter, _ = await waiting(session)
        transport = Recording()

        said = await attempt(session, letter, transport)

        assert said is None
        assert letter.status is MessageStatus.SENT
        [out] = transport.seen
        assert (out.to, out.from_email, out.in_reply_to) == (PARTNERS, BOX, None)

    async def test_the_redirect_pass_goes_this_way(self, session: AsyncSession) -> None:
        """Проход переадресации шлёт письмо этим путём: итог строки — слово общего пути."""
        letter, _ = await waiting(session)
        transport = Recording()

        passed = await run(session, Model(), now=NEXT_MONDAY, transport=transport)

        assert passed.delivered == {letter.thread_id: thread_send.SENT}
        [out] = transport.seen
        assert (out.to, out.in_reply_to) == (PARTNERS, None)


@pytest.mark.usefixtures("legal")
class TestTheLetterDoesNotGo:
    async def test_a_thread_led_by_a_person_stops_the_letter(self, session: AsyncSession) -> None:
        """Переписку ведёт человек — письмо снято с его причиной, почта его не видела."""
        letter, reply = await waiting(session)
        transport = Recording()

        said = await attempt(
            session,
            letter,
            transport,
            held="лид взят в работу",
            in_reply_to=reply.inbound_message_id,
        )

        assert said == "лид взят в работу"
        assert letter.status is MessageStatus.STOPPED
        assert letter.failure_reason == "лид взят в работу"
        assert transport.seen == []

    async def test_out_of_hours_it_waits_with_its_branch(self, session: AsyncSession) -> None:
        """Не сейчас — письмо ждёт в очереди переписки, причина словами; ветка ничего не меняет."""
        letter, reply = await waiting(session)
        transport = Recording()

        said = await attempt(
            session, letter, transport, now=SATURDAY, in_reply_to=reply.inbound_message_id
        )

        assert (said or "").startswith("ждёт рабочего времени получателей")
        assert letter.status is MessageStatus.QUEUED
        assert transport.seen == []


@pytest.mark.usefixtures("legal")
async def test_a_failed_row_waits_and_the_pass_goes_on(
    session: AsyncSession, caplog: pytest.LogCaptureFixture
) -> None:
    """Сбой строки — откат и строка журнала, следующая строка идёт своим чередом; упавшая
    получает отметку попытки и ждёт паузу. Строки, которой нет, проход не замечает."""
    first, _ = await asked(session)
    await Inbox(session, now=NOW).accept(
        another(
            first,
            "Sorry, better contact the necessary Department via sales-team@brand.example.test",
            sender=WROTE_TO,
            message_id="<in-1b@brand.test>",
        )
    )
    await session.commit()
    ids = select(LeadRedirectModel.id).order_by(LeadRedirectModel.id)
    broken, fine = (await session.scalars(ids)).all()

    async def step(row: LeadRedirectModel) -> str:
        if row.id == broken:
            raise RuntimeError("строка упала")
        return f"строка №{row.id}"

    async with on_its_own(session) as passing:
        done = await thread_send.each_row(
            passing,
            LeadRedirectModel,
            [broken, fine + 1000, fine],
            step,
            failed="проверка: строка №%s упала",
            tried=LATER,
        )

    assert done == {first.thread_id: f"строка №{fine}"}
    assert f"проверка: строка №{broken} упала" in caplog.text
    marks = await session.execute(select(LeadRedirectModel.id, LeadRedirectModel.tried_at))
    assert dict(marks.tuples().all()) == {broken: LATER, fine: None}


@pytest.mark.usefixtures("legal")
async def test_a_mark_that_cannot_be_written_does_not_stop_the_pass(
    session: AsyncSession, caplog: pytest.LogCaptureFixture
) -> None:
    """Отметка попытки не записалась — строка журнала, а не падение прохода."""
    _, reply = await asked(session)

    async with on_its_own(session) as passing:
        await thread_send.mark_tried(passing, ReplyModel, reply.id, LATER)  # у ответа отметки нет

    assert f"отметка попытки строки №{reply.id} (ReplyModel) не записалась" in caplog.text
