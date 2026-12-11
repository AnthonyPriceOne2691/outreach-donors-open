"""Проход вида ответа рекламодателя (`replies/reply_kind_pass.py`, 01.12.2026).

Проверяется: уверенный отказ модели ставится «в отказ» тем же путём, что кнопка, и закрывает ранние
ждущие ответы диалога; снимок вида — у каждого прочитанного, второй раз модель его не читает; отказ не
ставится, если в диалоге уже решал человек (или отказала модель) или мы уже ответили, а парковка лида
решением не считается; модель не ответила — спросим снова; потолок расхода — проход встаёт; «Взять в
работу» снимает отказ модели со всего диалога.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from backend.features.core.domain import AuditAction, ReplyDecision
from backend.features.core.models.access import AuditLogModel
from backend.features.core.models.outreach import MessageModel, ReplyModel
from backend.features.letters.chain import ANSWER_STEP
from backend.features.replies import lead_refusal, reply_kind_pass
from httpx import AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from tests.conftest import bearer
from tests.model_bills import HoldBook
from tests.test_advertiser_reply import Model
from tests.test_lead_handoff import hook, queue
from tests.test_lead_refusal import _refusal, _two_answers, park, token
from tests.test_letters_advertisers import NOW
from tests.test_replies_inbox import inbound_secret, sent

__all__ = ["hook", "inbound_secret", "queue", "sent", "token"]  # фикстуры — отсюда их видит pytest

REFUSED_WORDS = "we are not interested right now"


def _by_text(user: str) -> str:
    """Модель по тексту ответа: отказ — где он есть, иначе вопрос о цене."""
    if REFUSED_WORDS in user:
        return json.dumps({"kind": "refusal", "quote": REFUSED_WORDS, "confidence": 0.97})
    return json.dumps(
        {"kind": "price_question", "quote": "Who are you, exactly?", "confidence": 0.9}
    )


async def _run(session: AsyncSession, model: Model) -> reply_kind_pass.Passed:
    return await reply_kind_pass.run(session, model.client(), now=NOW, limit=20)


async def _fresh(session: AsyncSession, *replies: ReplyModel) -> list[ReplyModel]:
    for reply in replies:
        await session.refresh(reply)
    return list(replies)


@pytest.mark.usefixtures("filled_legal", "hook")
class TestPass:
    async def test_a_sure_refusal_is_refused_and_covers_the_earlier_answer(
        self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        first, second = await _two_answers(session, monkeypatch)

        passed = await _run(session, Model(_by_text))

        assert (passed.read, passed.refused, passed.held, passed.retry) == (2, 1, 0, 0)
        first, second = await _fresh(session, first, second)
        assert second.decision == ReplyDecision.REFUSED
        assert second.reviewed_by == lead_refusal.MODEL_BY
        assert first.decision == ReplyDecision.REFUSED  # ранний ждал — закрыт тем же решением
        assert second.model_parse is not None
        assert second.model_parse["stage"] == "advertisers"
        assert second.model_parse["kind"] == "refusal"
        assert second.model_parse["refused"] is True
        assert first.model_parse is not None
        assert first.model_parse["kind"] == "price_question"
        assert first.model_parse["refused"] is False
        journal = (
            await session.scalars(
                select(AuditLogModel).where(AuditLogModel.action == AuditAction.LEAD_REFUSED)
            )
        ).all()
        assert [(entry.details or {})["действие"] for entry in journal] == [
            "лид — в отказ: решила модель"
        ]
        assert (journal[0].details or {})["слова ответа"] == REFUSED_WORDS

    async def test_the_model_reads_a_reply_once(
        self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await _two_answers(session, monkeypatch)
        model = Model(_by_text)

        await _run(session, model)
        again = await _run(session, model)

        assert len(model.seen) == 2
        assert again.read == 0

    async def test_no_refusal_when_a_human_already_decided_in_the_dialog(
        self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        first, second = await _two_answers(session, monkeypatch)
        first.reviewed_by, first.reviewed_at = "анна@site-sample.com", NOW
        await session.commit()

        passed = await _run(session, Model(_by_text))

        assert (passed.read, passed.refused, passed.held) == (1, 0, 1)
        (second,) = await _fresh(session, second)
        assert second.decision is None
        assert second.reviewed_at is None
        assert second.model_parse is not None
        assert second.model_parse["held"] == "в диалоге уже решал человек"

    async def test_our_parking_does_not_hold_a_refusal_of_a_new_answer(
        self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Парковка лида (02.12.2026: ему пишет система) — не решение человека: новый ответ с отказом
        встаёт «в отказ», как в диалоге без решений. Метку парковки снимает проход писем, не отказ."""
        first, second = await _two_answers(session, monkeypatch)
        park(first, ReplyDecision.CLARIFIED)
        await session.commit()

        passed = await _run(session, Model(_by_text))

        assert (passed.read, passed.refused, passed.held) == (1, 1, 0)
        first, second = await _fresh(session, first, second)
        assert (second.decision, second.reviewed_by) == (
            ReplyDecision.REFUSED,
            lead_refusal.MODEL_BY,
        )
        assert second.model_parse is not None
        assert second.model_parse["held"] is None
        assert first.decision == ReplyDecision.CLARIFIED

    async def test_a_model_refusal_still_holds_a_new_refusal(
        self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Отказ модели — решение, как и до парковки: второй отказ в диалоге ставит человек."""
        first, second = await _two_answers(session, monkeypatch)
        park(first, ReplyDecision.REFUSED)  # отказ модели — те же поля
        await session.commit()

        passed = await _run(session, Model(_by_text))

        assert (passed.read, passed.refused, passed.held) == (1, 0, 1)
        (second,) = await _fresh(session, second)
        assert second.reviewed_at is None
        assert second.model_parse is not None
        assert second.model_parse["held"] == "в диалоге уже решал человек"

    async def test_no_refusal_after_our_answer_in_the_dialog(
        self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        reply = await _refusal(session, monkeypatch)
        await session.execute(
            update(MessageModel)
            .where(MessageModel.thread_id == reply.thread_id)
            .values(step=ANSWER_STEP)
        )
        await session.commit()

        passed = await _run(session, Model(_by_text))

        assert (passed.refused, passed.held) == (0, 1)
        (reply,) = await _fresh(session, reply)
        assert reply.decision is None
        assert reply.model_parse is not None
        assert reply.model_parse["held"] == "мы уже ответили в переписке"

    async def test_a_model_that_does_not_answer_is_asked_again(
        self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        reply = await _refusal(session, monkeypatch)

        passed = await _run(session, Model(status=401))

        assert (passed.read, passed.retry) == (0, 1)
        (reply,) = await _fresh(session, reply)
        assert reply.model_parse is None
        assert reply.reviewed_at is None

    async def test_the_pass_stops_at_the_model_cap(
        self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, model_holds: HoldBook
    ) -> None:
        reply = await _refusal(session, monkeypatch)
        model_holds.refuse = "не хватает лимита части «Аутрич»"

        passed = await _run(session, Model(_by_text))

        assert passed.stopped is not None
        assert passed.read == 0
        (reply,) = await _fresh(session, reply)
        assert reply.model_parse is None


@pytest.mark.usefixtures("filled_legal", "hook")
class TestTakeLiftsTheModelRefusal:
    async def test_take_lifts_a_model_refusal_for_the_whole_dialog(
        self,
        session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
        client: AsyncClient,
        token: str,
        queue: Any,
    ) -> None:
        first, second = await _two_answers(session, monkeypatch)
        await _run(session, Model(_by_text))

        taken = await client.post(f"/api/replies/{second.id}/lead", headers=bearer(token))

        assert taken.status_code == 200, taken.text
        first, second = await _fresh(session, first, second)
        assert second.decision != ReplyDecision.REFUSED
        assert lead_refusal.MODEL_BY not in {first.reviewed_by, second.reviewed_by}
        assert first.reviewed_at is not None  # ранний — тоже в работе

    async def test_a_human_refusal_is_not_lifted_by_take(
        self,
        session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
        client: AsyncClient,
        token: str,
        queue: Any,
    ) -> None:
        reply = await _refusal(session, monkeypatch)
        await client.post(f"/api/replies/{reply.id}/lead/refuse", headers=bearer(token))

        taken = await client.post(f"/api/replies/{reply.id}/lead", headers=bearer(token))

        assert taken.status_code == 409
        (reply,) = await _fresh(session, reply)
        assert reply.decision == ReplyDecision.REFUSED
