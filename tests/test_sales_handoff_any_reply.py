"""«Передать в CRM» у диалога продаж, чей ответ уже разобран, и отказ отписавшемуся (слово владельца
30.11.2026): маршрут `POST /api/sales/threads/{N}/handoff`, помощники и подставная
очередь — из `tests/test_api_sales_handoff.py`."""

from __future__ import annotations

import pytest
from backend.features.core.domain import ReplyKind
from backend.features.sales.models import SalesHandoffModel
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from tests.test_api_sales_handoff import (
    UNSURE,
    MakeUser,
    Queue,
    SignIn,
    _handoffs,
    _path,
    _seller,
    _thread,
    _waiting,
    queue,
)
from tests.test_sales_switch import sales_switched_on

#: Фикстуры соседних файлов: подставная очередь продаж и продажи включены — передача лида идёт.
__all__ = ["queue", "sales_switched_on"]

pytestmark = pytest.mark.asyncio


#: Снимок ответа, по которому модуль продаж закрыл адрес: «просит не писать» словами, без человека.
CLOSED_ADDRESS = {
    "stage": "sales",
    "route": "unsubscribe",
    "waits": False,
    "reason": "просит не писать",
}


@pytest.mark.parametrize("how", ["reply", "closed"], ids=["отписка", "адрес закрыт"])
async def test_a_lead_who_asked_not_to_write_is_refused_in_words(
    session: AsyncSession,
    client: AsyncClient,
    make_user: MakeUser,
    sign_in: SignIn,
    queue: Queue,
    how: str,
) -> None:
    """Отписался — звонить нельзя: примета та же, что у состояния «отписался» (`outreach/threads`),
    и кнопки у такого диалога нет; сервер отказывает и сам, если позовут мимо экрана."""
    dialog = await _waiting(session)
    if how == "reply":
        dialog.reply.kind = ReplyKind.UNSUBSCRIBE
    else:
        dialog.reply.model_parse = dict(CLOSED_ADDRESS)
    await session.commit()
    _, headers = await _seller(make_user, sign_in)
    assert (await _thread(client, dialog.thread.id, headers))["card"]["state"] == "unsubscribed"

    response = await client.post(_path(dialog.thread.id), headers=headers)

    assert response.status_code == 409
    assert response.json()["detail"] == (
        f"лид диалога №{dialog.thread.id} просил больше не писать — в CRM его не передают: "
        "звонить тому, кто отписался, нельзя"
    )
    assert await _handoffs(session, dialog.thread.id) == 0
    assert queue == []


async def test_an_answer_closed_without_a_reply_is_still_handed_over(
    session: AsyncSession, client: AsyncClient, make_user: MakeUser, sign_in: SignIn, queue: Queue
) -> None:
    """Слово владельца 30.11.2026: ответ закрыли без ответа, а лида передают — снимать с ожидания
    нечего, передача заводится, как у ждущего ответа."""
    dialog = await _waiting(session)
    dialog.reply.model_parse = {**UNSURE, "waits": False, "reason": "закрыт без ответа: кто-то"}
    await session.commit()
    _, headers = await _seller(make_user, sign_in)
    assert (await _thread(client, dialog.thread.id, headers))["card"]["state"] == "replied"

    response = await client.post(_path(dialog.thread.id), headers=headers)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["released"] == []
    assert body["said"] == (
        "Лид передан телемаркетологу: сделка в Kommo и сообщение в Telegram уходят задачей очереди "
        "продаж."
    )
    row = await session.scalar(
        select(SalesHandoffModel).where(SalesHandoffModel.thread_id == dialog.thread.id)
    )
    assert row is not None
    assert queue == [row.id]
