"""Строка 52. Учёт отказов домена через подписанный вебхук без сети."""

from __future__ import annotations

import json
import logging
from contextlib import nullcontext
from threading import get_ident
from unittest.mock import Mock

import pytest
from backend.api.events import routes
from backend.features.core.domain import MessageStatus
from backend.features.core.models.outreach import MessageModel, SenderModel
from backend.features.letters import events
from backend.shared import queue
from httpx import AsyncClient
from redis.exceptions import RedisError
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession
from tests import test_delivery_events as delivery
from tests.test_delivery_events_repeat import _deliver, _event
from tests.test_domain_day import _Board, _Redis

sent_letter = delivery.sent


@pytest.mark.parametrize("unavailable", [False, True])
async def test_domain_refusals_after_commit(
    client: AsyncClient,
    session: AsyncSession,
    sent_letter: MessageModel,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    unavailable: bool,
) -> None:
    """Одна пачка дважды. Чужой отказ исключён, сбой учёта не отменяет доставку вебхука."""
    private, public = delivery._keypair()
    monkeypatch.setattr("backend.config.outreach.EVENTS_PUBLIC_KEY", public)
    caplog.set_level(logging.INFO, logger=routes.__name__)
    board = _Board()
    store = Mock(wraps=_Redis(board))
    if unavailable:
        store.set.side_effect = RedisError("synthetic failure")
    main_thread = get_ident()
    order: list[str] = []

    def committed(sync_session: object) -> None:
        order.append("commit")

    def connect() -> nullcontext[Mock]:
        assert get_ident() != main_thread
        order.append("redis")
        return nullcontext(store)

    monkeypatch.setattr(queue, "connection", connect)
    letter = sent_letter.id
    batch = [
        _event("bounce", letter, "foreign", email="other@foreign.example"),
        _event("bounce", letter, "hard", email=delivery.TO, status="5.1.1"),
        _event("bounce", letter, "soft", email=delivery.TO, type="blocked"),
    ]
    event.listen(session.sync_session, "after_commit", committed)
    try:
        first = await _deliver(client, private, batch)
        again = await _deliver(client, private, batch)
    finally:
        event.remove(session.sync_session, "after_commit", committed)

    assert first.status_code == again.status_code == 200
    assert first.json()["accepted"] is True
    assert first.json()["unknown"] == 1
    assert first.json()["bounced"] == 1
    assert again.json()["bounced"] == 0
    await session.refresh(sent_letter)
    assert sent_letter.status is MessageStatus.BOUNCED
    assert sent_letter.next_action_at is None
    assert order.count("redis") == 2
    assert order[0] == "commit"
    assert order[-2:] == ["commit", "redis"]
    messages = [r.getMessage() for r in caplog.records if r.name == routes.__name__]
    if unavailable:
        assert store.set.call_count == 2
        assert board.data == {}
        assert any("RedisError" in line and "сохранены" in line for line in messages)
        return

    rows = [json.loads(raw) for raw in board.data.values()]
    assert len(rows) == 2
    assert {row["domain"] for row in rows} == {"mail-a.example"}
    assert {row["kind"] for row in rows} == {"bounce", "blocked"}
    assert next(row["reason"] for row in rows if row["kind"] == "bounce") == "no_mailbox"
    for kind in ("bounce", "blocked"):
        assert messages.count(f"Новые отказы домена mail-a.example — {kind}: 1") == 1


async def test_empty_sender_domain_warns_without_redis(
    client: AsyncClient,
    session: AsyncSession,
    sent_letter: MessageModel,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Пустой после нормализации домен не мешает сохранить отказ по нашему письму."""
    sender = await session.get(SenderModel, sent_letter.sender_id)
    assert sender is not None
    sender.domain = "  ...  "
    await session.flush()
    sender_id = sender.id
    private, public = delivery._keypair()
    monkeypatch.setattr("backend.config.outreach.EVENTS_PUBLIC_KEY", public)
    connect = Mock(side_effect=AssertionError("Пустой домен не требует Redis"))
    monkeypatch.setattr(queue, "connection", connect)
    caplog.set_level(logging.WARNING, logger=events.__name__)
    batch = [_event("bounce", sent_letter.id, "empty-domain", email=delivery.TO)]

    answer = await _deliver(client, private, batch)

    assert answer.status_code == 200, answer.text
    assert answer.json()["accepted"] is True
    assert answer.json()["bounced"] == 1
    assert answer.json()["unknown"] == 0
    await session.refresh(sent_letter)
    assert sent_letter.status is MessageStatus.BOUNCED
    assert sent_letter.next_action_at is None
    connect.assert_not_called()
    warnings = [
        record.getMessage()
        for record in caplog.records
        if record.name == events.__name__ and record.levelno == logging.WARNING
    ]
    assert warnings == [f"Не определён домен отправителя №{sender_id} для учёта отказов"]
