"""Автопередача лида рекламодателя в Kommo по виду ответа (`replies/lead_auto.py`, 07.12.2026).

Проверяется: уверенный «интерес» при включённом рубильнике и заданном теге берёт лид в работу от имени
модели тем же путём, что кнопка (журнал действий, строка сделки, задача после коммита); рубильник
выключен, тега нет, вид не уверенный, в диалоге решал человек, раньше ждёт другой ответ, по переписке
уже есть запись Kommo — лид ждёт человека, а в снимке — почему; очередь не ответила — строка ждёт
круга повторов; человек перебирает взятый моделью лид кнопкой, и вторая сделка не заводится.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import timedelta
from typing import Any

import pytest
from backend.config import outreach as outreach_cfg
from backend.config import reply_kind as reply_kind_cfg
from backend.features.core.domain import AuditAction
from backend.features.core.models.access import AuditLogModel
from backend.features.core.models.lead_kommo import LeadKommoModel
from backend.features.core.models.outreach import ReplyModel
from backend.features.lead_kommo import handoff, jobs
from backend.features.replies import lead_auto, reply_kind_pass
from backend.features.replies.lead_decision import MODEL_BY
from backend.features.replies.pipeline import Inbox
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from tests.conftest import bearer
from tests.test_advertiser_reply import Model
from tests.test_lead_handoff import hook, queue
from tests.test_lead_kommo import tagged
from tests.test_lead_refusal import token
from tests.test_letters_advertisers import NOW, SECRET, answer_to, sent_offer
from tests.test_replies_inbox import inbound_secret, sent

__all__ = ["hook", "inbound_secret", "queue", "sent", "tagged", "token"]  # фикстуры — для pytest

INTERESTED = "Yes, we are interested in a sponsored post, please send the details."
QUESTION = "Who are you, exactly?"
WORDS = "we are interested in a sponsored post"


def _by_text(confidence: float = 0.95) -> Model:
    """Модель по тексту: интерес — где он есть (с дословными словами), иначе вопрос о цене."""

    def answer(user: str) -> str:
        if WORDS in user:
            return json.dumps({"kind": "interested", "quote": WORDS, "confidence": confidence})
        return json.dumps({"kind": "price_question", "quote": QUESTION, "confidence": 0.9})

    return Model(answer)


@pytest.fixture
def auto(monkeypatch: pytest.MonkeyPatch, tagged: None) -> list[int]:
    """Рубильник включён, тег задан; задачи сделки — в список, а не в Redis."""
    monkeypatch.setattr(reply_kind_cfg, "LEAD_KOMMO_AUTO", True)
    queued: list[int] = []
    monkeypatch.setattr(jobs, "queue", queued.append)
    return queued


async def _answers(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, *texts: str
) -> list[ReplyModel]:
    """Ответы одного собеседника на наш оффер — по часу друг за другом, все ждут человека."""
    monkeypatch.setattr(outreach_cfg, "INBOUND_SECRET", SECRET)
    letter = await sent_offer(session)
    replies = []
    for hour, text in enumerate(texts):
        mail = replace(answer_to(letter, text), message_id=f"<in-{hour}@brand.test>")
        got = await Inbox(session, now=NOW + timedelta(hours=hour)).accept(mail)
        await session.commit()
        reply = await session.get(ReplyModel, got.reply_id)
        assert reply is not None
        replies.append(reply)
    return replies


async def _run(session: AsyncSession, model: Model) -> reply_kind_pass.Passed:
    return await reply_kind_pass.run(session, model.client(), now=NOW, limit=20)


async def _rows(session: AsyncSession) -> list[LeadKommoModel]:
    return list((await session.scalars(select(LeadKommoModel))).all())


async def _held(session: AsyncSession, reply: ReplyModel) -> str | None:
    """Лид не взят, сделки нет — и почему, словами снимка."""
    await session.refresh(reply)
    assert reply.reviewed_at is None
    assert reply.model_parse is not None
    assert reply.model_parse["handed"] is False
    return reply.model_parse["hand_held"]


@pytest.mark.usefixtures("filled_legal", "hook")
class TestHand:
    async def test_a_sure_interest_takes_the_lead_and_queues_the_deal(
        self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, auto: list[int]
    ) -> None:
        (reply,) = await _answers(session, monkeypatch, INTERESTED)

        passed = await _run(session, _by_text())

        assert (passed.read, passed.handed) == (1, 1)
        await session.refresh(reply)
        assert reply.reviewed_by == MODEL_BY
        assert reply.reviewed_at is not None
        assert reply.decision is None  # взят в работу, а не в отказ и не на письме системы
        assert reply.model_parse is not None
        assert reply.model_parse["handed"] is True
        assert reply.model_parse["hand_held"] is None
        (row,) = await _rows(session)
        assert (row.reply_id, row.thread_id) == (reply.id, reply.thread_id)
        assert (row.state, row.started_by) == (handoff.State.PENDING.value, MODEL_BY)
        assert auto == [row.id]  # задача — после коммита, одна
        journal = (
            await session.scalars(
                select(AuditLogModel).where(AuditLogModel.action == AuditAction.LEAD_TAKEN)
            )
        ).all()
        assert [(entry.details or {})["действие"] for entry in journal] == [lead_auto.ACTION]
        assert (journal[0].details or {})["слова ответа"] == WORDS

    async def test_switched_off_the_lead_waits_for_a_human(
        self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, auto: list[int]
    ) -> None:
        monkeypatch.setattr(reply_kind_cfg, "LEAD_KOMMO_AUTO", False)
        (reply,) = await _answers(session, monkeypatch, INTERESTED)

        passed = await _run(session, _by_text())

        assert passed.handed == 0
        assert await _held(session, reply) == lead_auto.SWITCHED_OFF
        assert await _rows(session) == []
        assert auto == []

    async def test_without_the_deal_tag_nothing_goes(
        self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, auto: list[int]
    ) -> None:
        monkeypatch.setattr(outreach_cfg, "LEAD_KOMMO_TAG", "")
        (reply,) = await _answers(session, monkeypatch, INTERESTED)

        await _run(session, _by_text())

        assert await _held(session, reply) == lead_auto.KOMMO_OFF
        assert auto == []

    async def test_an_unsure_interest_waits_for_a_human(
        self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, auto: list[int]
    ) -> None:
        (reply,) = await _answers(session, monkeypatch, INTERESTED)

        await _run(session, _by_text(confidence=0.6))

        assert await _held(session, reply) == reply_kind_pass.UNSURE
        assert await _rows(session) == []

    async def test_an_earlier_waiting_answer_keeps_the_dialog_with_a_human(
        self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, auto: list[int]
    ) -> None:
        first, second = await _answers(session, monkeypatch, QUESTION, INTERESTED)

        await _run(session, _by_text())

        assert await _held(session, second) == reply_kind_pass.EARLIER
        await session.refresh(first)
        assert first.reviewed_at is None
        assert auto == []

    async def test_a_human_decision_in_the_dialog_holds_it(
        self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, auto: list[int]
    ) -> None:
        first, second = await _answers(session, monkeypatch, QUESTION, INTERESTED)
        first.reviewed_by, first.reviewed_at = "анна@site-sample.com", NOW
        first.model_parse = {"stage": "advertisers"}  # прочитан раньше: проход берёт только второй
        await session.commit()

        await _run(session, _by_text())

        assert await _held(session, second) == "в диалоге уже решал человек"
        assert auto == []

    async def test_a_dialog_already_in_kommo_gets_no_second_deal(
        self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, auto: list[int]
    ) -> None:
        (reply,) = await _answers(session, monkeypatch, INTERESTED)
        row = await handoff.start(session, reply, by="разовая запись", now=NOW)
        assert row is not None
        row.state, row.kommo_lead_id = handoff.State.DONE.value, 34_000_001
        await session.commit()

        await _run(session, _by_text())

        held = await _held(session, reply)
        assert held is not None
        assert held.startswith("по переписке уже есть запись Kommo")
        assert len(await _rows(session)) == 1
        assert auto == []

    async def test_a_down_queue_leaves_the_row_for_the_retry_pass(
        self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, auto: list[int]
    ) -> None:
        def down(_row_id: int) -> None:
            raise ConnectionError("redis лежит")

        monkeypatch.setattr(jobs, "queue", down)
        (reply,) = await _answers(session, monkeypatch, INTERESTED)

        passed = await _run(session, _by_text())

        assert passed.handed == 1
        (row,) = await _rows(session)
        assert row.state == handoff.State.PENDING.value
        assert row.due_at is not None  # круг повторов возьмёт её по сроку
        await session.refresh(reply)
        assert reply.reviewed_by == MODEL_BY


@pytest.mark.usefixtures("filled_legal", "hook")
class TestHumanOverModel:
    async def test_take_over_a_model_take_gets_no_second_deal(
        self,
        session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
        client: AsyncClient,
        token: str,
        queue: Any,
        auto: list[int],
    ) -> None:
        (reply,) = await _answers(session, monkeypatch, INTERESTED)
        await _run(session, _by_text())

        taken = await client.post(f"/api/replies/{reply.id}/lead", headers=bearer(token))

        assert taken.status_code == 200, taken.text
        await session.refresh(reply)
        assert reply.reviewed_by == "анна@site-sample.com"  # решение человека — поверх модели
        count = await session.scalar(select(func.count()).select_from(LeadKommoModel))
        assert count == 1
