"""Состояние попытки отправки глазами независимой сессии базы."""

from __future__ import annotations

import pytest
from backend.features.core.domain import MessageStatus
from backend.features.core.models.outreach import MessageModel
from backend.features.letters.sending import SendError, Sending
from backend.features.letters.transport import MaybeSentError, Outgoing, TransportError
from tests.committed_db import committed_sessions
from tests.test_send_race import NOW, _one_letter


@pytest.mark.parametrize("refused", [True, False])
async def test_attempt_is_committed_before_transport_and_only_refusal_requeues(
    filled_legal: None, refused: bool
) -> None:
    """Явный отказ возвращает письмо, обрыв оставляет след попытки."""
    async with committed_sessions() as factory:
        letter_id = await _one_letter(factory)
        seen: list[tuple[int, str]] = []

        class CheckingTransport:
            name = "checking"
            real = False

            async def send(self, outgoing: Outgoing) -> str:
                async with factory() as observer:
                    letter = await observer.get(MessageModel, letter_id)
                    assert letter is not None
                    assert letter.status is MessageStatus.SENDING
                    assert letter.sender_id is not None
                    assert letter.internet_message_id == outgoing.internet_message_id
                    seen.append((letter.sender_id, outgoing.internet_message_id))
                if refused:
                    raise TransportError("Платформа отказала")
                raise MaybeSentError("Ответ потерян")

        async with factory() as session:
            sending = Sending(session, CheckingTransport(), now=NOW)
            if refused:
                with pytest.raises(SendError, match="Платформа отказала") as caught:
                    await sending.send(letter_id)
                assert isinstance(caught.value.__cause__, TransportError)
            else:
                with pytest.raises(MaybeSentError, match="Ответ потерян"):
                    await sending.send(letter_id)

        assert len(seen) == 1
        async with factory() as observer:
            saved = await observer.get(MessageModel, letter_id)
            assert saved is not None
            if refused:
                assert saved.status is MessageStatus.QUEUED
                assert saved.sender_id is None
                assert saved.internet_message_id is None
            else:
                assert saved.status is MessageStatus.SENDING
                assert (saved.sender_id, saved.internet_message_id) == seen[0]
