"""Автор телефона и автор последнего письма в передаче на синтетических данных."""

from __future__ import annotations

from datetime import timedelta

import httpx
import pytest
from backend.features.sales.kommo import KommoFixture
from sqlalchemy.ext.asyncio import AsyncSession
from tests.test_sales_handoff import Alerts, alerts, api, deps, hand_off, http, sent
from tests.test_sales_handoff_rows import SENT_AT, answer, sales_dialog
from tests.test_sales_phone_words import FIRST, SECOND
from tests.test_sales_switch import sales_switched_on
from tests.test_sales_telegram import GROUP, PERSONAL, Recorder

__all__ = ["alerts", "api", "http", "sales_switched_on"]

ASSISTANT = "assistant@acme.example.test"
DIRECTOR = "director@acme.example.test"


@pytest.mark.parametrize(
    ("latest", "numbers", "expected"),
    [
        pytest.param(DIRECTOR, (FIRST,), f"{FIRST} ({ASSISTANT})", id="different-author"),
        pytest.param(ASSISTANT, (FIRST,), FIRST, id="same-author"),
        pytest.param(ASSISTANT.upper(), (FIRST,), FIRST, id="same-author-uppercase"),
        pytest.param(DIRECTOR, (FIRST, SECOND), f"{FIRST}, {SECOND}", id="two-numbers"),
    ],
)
async def test_phone_author_in_kommo_and_telegram(
    session: AsyncSession,
    http: httpx.AsyncClient,
    api: Recorder,
    alerts: Alerts,
    latest: str,
    numbers: tuple[str, ...],
    expected: str,
) -> None:
    dialog = await sales_dialog(session, email=DIRECTOR, text=", ".join(numbers))
    dialog.reply.from_email = ASSISTANT
    dialog.reply.model_parse = {"stage": "sales", "phones": list(numbers)}
    later = await answer(
        session,
        dialog.thread,
        dialog.message,
        "Давайте созвонимся завтра.",
        at=SENT_AT + timedelta(days=2),
        sender=latest,
    )
    await session.flush()
    kommo = KommoFixture()
    row = await hand_off(session, dialog, deps(http, alerts, kommo))

    assert row.noted_reply_id == later.id
    assert row.told_reply_id == later.id
    [note] = kommo.leads[9301].notes.values()
    assert later.raw_body in note
    assert note.splitlines()[1].startswith(f"От: {latest}")
    line = f"Телефон: {expected}"
    assert note.splitlines()[2] == line
    [(personal, message), (group, copy)] = sent(api)
    assert (personal, group) == (PERSONAL, GROUP)
    assert message.splitlines()[-1] == line
    assert copy == message
