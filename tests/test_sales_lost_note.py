"""Новое письмо переданного лида при отказе или потере подтверждения примечания.

Синтетический диалог, штатная база тестов, подставные Kommo и Telegram.
Проверяем обе ссылки в одном сообщении и отсутствие повторной передачи.
"""

from __future__ import annotations

from datetime import timedelta

import httpx
import pytest
from backend.features.sales import handoff
from backend.features.sales.kommo import (
    KommoAuthError,
    KommoError,
    KommoFixture,
    KommoFormatError,
    KommoRefusedError,
    KommoUnconfirmedError,
)
from backend.features.sales.models import HandoffKommo
from sqlalchemy.ext.asyncio import AsyncSession
from tests.test_sales_handoff import (
    AGAIN,
    APP,
    DEAL,
    HEAD,
    NOW,
    Alerts,
    alerts,
    api,
    deps,
    hand_off,
    http,
    sent,
)
from tests.test_sales_handoff_message_retry import DOWN, resend
from tests.test_sales_handoff_rows import Dialog, answer, sales_dialog
from tests.test_sales_switch import sales_switched_on
from tests.test_sales_telegram import GROUP, PERSONAL, Recorder, ok

__all__ = ["alerts", "api", "http", "sales_switched_on"]

DEAL_ONLY = f"{AGAIN}Ссылка на сделку в коммо: {DEAL}"


class NoteKommo(KommoFixture):
    """Первое примечание принято, исход следующего задаёт сценарий."""

    failure: KommoError | None = None
    calls = 0

    async def add_note(self, lead_id: int, text: str) -> int:
        self.calls += 1
        if self.failure is not None:
            raise self.failure
        return await super().add_note(lead_id, text)


def _with_dialog(dialog: Dialog) -> str:
    return f"{DEAL_ONLY}\nПисьмо в сервисе: {APP}/threads/{dialog.thread.id}"


@pytest.mark.parametrize(
    ("failure", "state"),
    [
        (KommoRefusedError("HTTP 404"), HandoffKommo.FAILED),
        (KommoFormatError("HTTP 200 без номера примечания"), HandoffKommo.DONE),
        (KommoAuthError("HTTP 401"), HandoffKommo.FAILED),
        (KommoUnconfirmedError("ответ потерян"), HandoffKommo.DONE),
    ],
    ids=["missing-deal", "empty-response", "refused", "lost-response"],
)
async def test_unconfirmed_note_links_to_the_letter_once(
    session: AsyncSession,
    http: httpx.AsyncClient,
    api: Recorder,
    alerts: Alerts,
    failure: KommoError,
    state: HandoffKommo,
) -> None:
    dialog = await sales_dialog(session)
    kommo = NoteKommo()
    work = deps(http, alerts, kommo)
    first = await hand_off(session, dialog, work)
    initial = f"{HEAD}Ссылка на сделку в коммо: {DEAL}"
    assert sent(api) == [(PERSONAL, initial), (GROUP, initial)]
    later = await answer(session, dialog.thread, dialog.message, "Уточню время.", at=NOW)
    kommo.failure = failure

    row = await hand_off(session, dialog, work)

    assert (row.id, row.kommo, row.kommo_lead_id) == (first.id, state, 9301)
    assert (row.told_reply_id, row.told_again, row.notified_link) == (later.id, True, DEAL)
    expected = _with_dialog(dialog)
    assert sent(api)[2:] == [(PERSONAL, expected), (GROUP, expected)]
    assert list(kommo.leads) == [9301]
    assert len(kommo.leads[9301].notes) == 1
    assert kommo.calls == 2
    assert len(alerts) == 1
    await handoff.process(session, row.id, work, kommo=False)
    assert sent(api)[2:] == [(PERSONAL, expected), (GROUP, expected)]
    assert kommo.calls == 2
    assert list(kommo.leads) == [9301]


async def test_confirmed_next_note_keeps_the_original_message(
    session: AsyncSession, http: httpx.AsyncClient, api: Recorder, alerts: Alerts
) -> None:
    dialog = await sales_dialog(session)
    kommo = NoteKommo()
    work = deps(http, alerts, kommo)
    await hand_off(session, dialog, work)
    await answer(session, dialog.thread, dialog.message, "Уточню время.", at=NOW)
    kommo.failure = KommoFormatError("пустой ответ")
    row = await hand_off(session, dialog, work)
    await handoff.process(session, row.id, work)
    assert kommo.calls == 2, "неподтверждённая запись не повторяется вслепую"
    assert sent(api)[2:] == [(PERSONAL, _with_dialog(dialog)), (GROUP, _with_dialog(dialog))]

    kommo.failure = None
    later = await answer(
        session, dialog.thread, dialog.message, "Время согласовано.", at=NOW + timedelta(hours=1)
    )
    row = await hand_off(session, dialog, work)

    assert (row.kommo, row.noted_reply_id) == (HandoffKommo.DONE, later.id)
    assert sent(api)[4:] == [(PERSONAL, DEAL_ONLY), (GROUP, DEAL_ONLY)]
    assert list(kommo.leads) == [9301]
    notes = list(kommo.leads[9301].notes.values())
    assert len(notes) == 2
    assert "Время согласовано." in notes[1]


@pytest.mark.parametrize("group_retry", [False, True], ids=["personal", "group"])
async def test_telegram_retry_keeps_the_dialog_link(
    session: AsyncSession,
    http: httpx.AsyncClient,
    api: Recorder,
    alerts: Alerts,
    group_retry: bool,
) -> None:
    dialog = await sales_dialog(session)
    kommo = NoteKommo()
    work = deps(http, alerts, kommo)
    await hand_off(session, dialog, work)
    await answer(session, dialog.thread, dialog.message, "Уточню время.", at=NOW)
    kommo.failure = KommoUnconfirmedError("ответ потерян")
    api.answers = [ok(), DOWN] if group_retry else [DOWN]
    row = await hand_off(session, dialog, work)
    at = row.telegram_due_at
    assert at is not None
    expected = _with_dialog(dialog)
    assert sent(api)[2] == (PERSONAL, expected)
    before = len(api.seen)
    api.answers = [ok()]

    row = await resend(session, row.id, http, alerts, at, kommo=kommo)

    delivered = [(GROUP, expected)] if group_retry else [(PERSONAL, expected), (GROUP, expected)]
    assert sent(api)[before:] == delivered
    assert row.telegram_due_at is None
    assert kommo.calls == 2
    assert list(kommo.leads) == [9301]
