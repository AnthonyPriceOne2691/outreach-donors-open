"""Запоздалый отказ почты не отменяет подтверждение или новую попытку."""

from __future__ import annotations

import pytest
from backend.features.core.domain import MessageStatus
from backend.features.core.models.outreach import MessageModel, SenderModel
from backend.features.letters import send_attempt, unknown_outcome
from backend.features.letters.sending import NotQueuedError, SendError, Sending
from backend.features.letters.transport import MaybeSentError, Outgoing, TransportError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from tests.committed_db import committed_sessions
from tests.conftest import make_sender
from tests.test_letters_unknown_race import NOW, _event, _letter, _sent_records, _spent
from tests.thread_letters import BOX, first_letter

Factory = async_sessionmaker[AsyncSession]
PREVIOUS = "<previous@previous.example.test>"
NEXT = "<next@mail.example.test>"


async def _queued(factory: Factory) -> int:
    async with factory() as session:
        letter = await first_letter(session)
        await make_sender(session, BOX)
        await session.commit()
        return letter.id


async def _another_attempt(factory: Factory, letter_id: int, sender_id: int) -> None:
    """Вторая сессия возвращает зависшее письмо и захватывает его заново."""
    async with factory() as other:
        letter = await other.get(MessageModel, letter_id)
        assert letter is not None
        await unknown_outcome.resolve(
            other,
            letter_id,
            unknown_outcome.Outcome.QUEUED,
            author_id=None,
            now=letter.updated_at + unknown_outcome.STUCK_AFTER,
        )
        await other.commit()
        await send_attempt.claim(other, letter, sender_id, NEXT)


class LateTransport:
    """Второй путь фиксирует результат до ответа первой попытке."""

    name = "late"
    real = False

    def __init__(self, factory: Factory, scenario: str) -> None:
        self.factory = factory
        self.scenario = scenario
        self.handed: list[Outgoing] = []
        self.sender_id: int | None = None

    async def send(self, outgoing: Outgoing) -> str:
        self.handed.append(outgoing)
        claimed = await _letter(self.factory, outgoing.message_id)
        assert claimed.status is MessageStatus.SENDING
        assert claimed.internet_message_id == outgoing.internet_message_id
        assert claimed.sender_id is not None
        self.sender_id = claimed.sender_id
        if self.scenario == "confirmed":
            report = await _event(self.factory, outgoing.message_id)
            assert report.resolved == 1
        elif self.scenario == "another":
            assert outgoing.internet_message_id != NEXT
            await _another_attempt(self.factory, outgoing.message_id, claimed.sender_id)
        elif self.scenario == "disconnect":
            raise MaybeSentError("Ответ потерян")
        raise TransportError("Платформа отказала")


@pytest.mark.parametrize("scenario", ["confirmed", "another", "disconnect"])
async def test_late_result_cannot_allow_a_second_send(filled_legal: None, scenario: str) -> None:
    """Подтверждение, другая попытка и обрыв исключают повторную передачу."""
    async with committed_sessions() as factory:
        letter_id = await _queued(factory)
        transport = LateTransport(factory, scenario)
        async with factory() as session:
            sending = Sending(session, transport, now=NOW)
            if scenario == "disconnect":
                with pytest.raises(MaybeSentError, match="Ответ потерян"):
                    await sending.send(letter_id)
            else:
                with pytest.raises(SendError, match="Платформа отказала") as caught:
                    await sending.send(letter_id)
                assert isinstance(caught.value.__cause__, TransportError)

        [outgoing] = transport.handed
        saved = await _letter(factory, letter_id)
        assert saved.sender_id == transport.sender_id
        assert saved.sender_id is not None
        expected_id = NEXT if scenario == "another" else outgoing.internet_message_id
        assert saved.internet_message_id == expected_id
        if scenario == "confirmed":
            assert saved.status is MessageStatus.SENT
            assert saved.sent_at is not None
            assert len(await _sent_records(factory)) == 1
            assert await _spent(factory) == 1
        else:
            assert saved.status is MessageStatus.SENDING
            assert saved.sent_at is None
            assert await _sent_records(factory) == []
            assert await _spent(factory) == 0

        async with factory() as retry:
            with pytest.raises(NotQueuedError):
                await Sending(retry, transport, now=NOW).send(letter_id)
        assert transport.handed == [outgoing]


async def test_refusal_restores_previous_sender_and_message_id(filled_legal: None) -> None:
    """Обычный отказ сохраняет след прежней попытки с другого ящика."""
    async with committed_sessions() as factory:
        letter_id = await _queued(factory)
        async with factory() as setup:
            address = "previous@previous.example.test"
            await make_sender(setup, address)
            previous = await setup.scalar(select(SenderModel).where(SenderModel.email == address))
            assert previous is not None
            previous.enabled = False
            previous_id = previous.id
            letter = await setup.get(MessageModel, letter_id)
            assert letter is not None
            letter.sender_id = previous_id
            letter.internet_message_id = PREVIOUS
            await setup.commit()

        transport = LateTransport(factory, "refused")
        async with factory() as session:
            with pytest.raises(SendError, match="Платформа отказала") as caught:
                await Sending(session, transport, now=NOW).send(letter_id)
            assert isinstance(caught.value.__cause__, TransportError)

        [outgoing] = transport.handed
        assert transport.sender_id is not None
        assert transport.sender_id != previous_id
        assert outgoing.internet_message_id != PREVIOUS
        saved = await _letter(factory, letter_id)
        assert saved.status is MessageStatus.QUEUED
        assert saved.sender_id == previous_id
        assert saved.internet_message_id == PREVIOUS
        assert saved.sent_at is None
        assert await _sent_records(factory) == []
        assert await _spent(factory) == 0
