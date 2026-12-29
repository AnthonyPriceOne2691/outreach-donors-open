"""Последняя сверка фактов ответа агента продаж перед подставным транспортом.

Первое письмо собирает штатная очередь. После черновика меняется база знаний.
Для ответа используется отдельный транспорт, все данные синтетические.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from backend.features.core.domain import DraftStatus, ReplyKind, Stage
from backend.features.core.models.agent import AgentDraftModel, AgentSettingsModel
from backend.features.core.models.outreach import MessageModel, ReplyModel
from backend.features.letters.answers import answer_reply
from backend.features.letters.chain import ANSWER_STEP
from backend.features.letters.sending import NotReadyError, Sending
from backend.features.sales import kb, mail
from backend.features.sales.models import SalesKbEntryModel
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from tests import test_sales_send_world as w
from tests.test_sales_last_look import ADDRESS, _prepared
from tests.test_sales_send import FIRST_DUE, _seen, _transports

BODY = "Здравствуйте! Аудит стоит $500. Обсудим сроки?"
EDITED = BODY.replace("$500", "$700")
REASON = "Запись «Аудит» изменена после черновика, поправьте ответ или запросите новый"


async def _price(session: AsyncSession, title: str) -> SalesKbEntryModel:
    item = kb.entry(kind="price_policy", language="ru", title=title, text="Стоимость $500.")
    return await kb.add(session, item, author="тест", author_id=None)


async def _draft(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> tuple[int, AgentDraftModel, SalesKbEntryModel]:
    world = await w.world(session, monkeypatch)
    _, first = await _prepared(session, world, followup=True)
    assert first.thread_id is not None
    assert first.sent_at is not None
    reply = ReplyModel(
        thread_id=first.thread_id,
        message_id=first.id,
        kind=ReplyKind.HUMAN,
        raw_body="Сколько стоит аудит?",
        from_email=ADDRESS,
        subject="Аудит",
        inbound_message_id="<audit@example.test>",
        created_at=first.sent_at + timedelta(minutes=1),
    )
    settings = AgentSettingsModel(
        stage=Stage.SALES,
        version=1,
        enabled=True,
        goal="Ответить на вопрос о цене",
        tone="Деловой",
        points=[],
        stop_topics=[],
    )
    session.add_all([reply, settings])
    await session.flush()
    price = await _price(session, "Аудит")
    draft = AgentDraftModel(
        reply_id=reply.id,
        settings_id=settings.id,
        status=DraftStatus.DRAFTED,
        body=BODY,
        meta={"kb_ids": [price.id], "kb_titles": {str(price.id): price.title}},
        model="test",
        prompt_version="test",
    )
    session.add(draft)
    await session.flush()
    await session.refresh(draft)
    assert price.updated_at <= draft.updated_at
    return first.thread_id, draft, price


async def _change(
    session: AsyncSession, draft: AgentDraftModel, price: SalesKbEntryModel, change: str
) -> None:
    if change == "delete":
        await session.delete(price)
    else:
        target = await _price(session, "Дизайн") if change == "other" else price
        statement = update(SalesKbEntryModel).where(SalesKbEntryModel.id == target.id)
        if change == "disable":
            statement = statement.values(active=False)
        else:
            statement = statement.values(text="Стоимость $700.")
        await session.execute(
            statement.values(updated_at=draft.updated_at + timedelta(seconds=1)).execution_options(
                synchronize_session=False
            )
        )
    await session.commit()


@pytest.mark.parametrize(
    ("change", "body"),
    [("price", BODY), ("disable", BODY), ("delete", BODY), ("price", f"  {BODY}\n")],
    ids=["corrected", "disabled", "deleted", "same-text-with-spaces"],
)
async def test_old_facts_stop_unchanged_answer_before_transport(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, change: str, body: str
) -> None:
    thread_id, draft, price = await _draft(session, monkeypatch)
    await _change(session, draft, price, change)
    source = _transports()

    with pytest.raises(NotReadyError) as refused:
        await answer_reply(
            session,
            Sending(session, source, now=FIRST_DUE),
            thread_id=thread_id,
            reply_id=draft.reply_id,
            body=body,
            author_id=None,
        )

    assert str(refused.value) == REASON
    assert _seen(source) == []
    await session.refresh(draft)
    assert draft.status is DraftStatus.DRAFTED
    assert draft.decided_at is None
    assert draft.sent_message_id is None
    # Общий агент разрешает повторную генерацию, пока у ответа нет строки письма.
    queued = await session.scalar(
        select(MessageModel.id).where(MessageModel.answers_reply_id == draft.reply_id)
    )
    assert queued is None


async def test_fact_changed_after_answer_preparation_is_checked_again(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Цена исправлена между подготовкой текста и последней сверкой отправки."""
    thread_id, draft, price = await _draft(session, monkeypatch)
    text = await mail.answer(session, thread_id, BODY, "Ответ")
    message = MessageModel(
        thread_id=thread_id,
        answers_reply_id=draft.reply_id,
        step=ANSWER_STEP,
        body=text,
    )
    await _change(session, draft, price, "price")

    with pytest.raises(NotReadyError) as refused:
        await mail.check(session, message)

    assert str(refused.value) == REASON


@pytest.mark.parametrize(
    ("change", "body"),
    [("price", EDITED), ("other", BODY)],
    ids=["human-correction", "unrelated-entry"],
)
async def test_corrected_answer_or_unrelated_change_reaches_transport(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, change: str, body: str
) -> None:
    thread_id, draft, price = await _draft(session, monkeypatch)
    await _change(session, draft, price, change)
    source = _transports()

    await answer_reply(
        session,
        Sending(session, source, now=FIRST_DUE),
        thread_id=thread_id,
        reply_id=draft.reply_id,
        body=body,
        author_id=None,
    )

    assert [out.to for out in _seen(source)] == [ADDRESS]
