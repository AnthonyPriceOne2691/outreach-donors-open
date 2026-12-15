"""Проход вида ответа рекламодателя (`replies/reply_kind_pass.py`, 01.12.2026).

Проверяется: уверенный отказ модели ставится «в отказ» тем же путём, что кнопка, и закрывает ранние
ждущие ответы диалога; снимок вида — у каждого прочитанного, второй раз модель его не читает; отказ не
ставится, если в диалоге уже решал человек (или отказала модель) или мы уже ответили, а парковка лида
решением не считается; модель не ответила — спросим снова; потолок расхода — проход встаёт; «Взять в
работу» снимает отказ модели со всего диалога. Сначала переадресация (15.12.2026): пока она ждёт,
модель ответ не читает; отказ, который она удержала, доводится по снимку, когда она решилась без
письма, — и только если его не держит ничто другое.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from backend.config import redirect as redirect_cfg
from backend.config import reply_kind as reply_kind_cfg
from backend.config import storage
from backend.features.core.domain import AuditAction, ReplyDecision
from backend.features.core.models.access import AuditLogModel
from backend.features.core.models.outreach import MessageModel, ReplyModel
from backend.features.core.models.redirect import LeadRedirectModel
from backend.features.letters.chain import ANSWER_STEP
from backend.features.replies import lead_refusal, reply_kind_pass
from backend.features.replies.advertiser_reply import UNSURE
from backend.features.replies.lead_redirect import State as Redirect
from backend.workers import reply_kind_jobs
from httpx import AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from tests.conftest import TEST_DSN, bearer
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


async def _redirect_row(
    session: AsyncSession, reply: ReplyModel, state: Redirect
) -> LeadRedirectModel:
    """Строка переадресации переписки ответа — как её ставит приём (`lead_redirect.note`)."""
    row = LeadRedirectModel(reply_id=reply.id, thread_id=reply.thread_id, state=state)
    session.add(row)
    await session.commit()
    return row


async def _held_by_redirect(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> tuple[ReplyModel, LeadRedirectModel]:
    """Уверенный отказ, который удержала переадресация: модель прочла ответ, пока строка «ждёт», —
    так читала до 15.12.2026, а теперь читает при выключенной переадресации."""
    monkeypatch.setattr(redirect_cfg, "ENABLED", False)
    reply = await _refusal(session, monkeypatch)
    row = await _redirect_row(session, reply, Redirect.PENDING)
    passed = await _run(session, Model(_by_text))
    monkeypatch.setattr(redirect_cfg, "ENABLED", True)
    assert (passed.read, passed.refused, passed.held) == (1, 0, 1)
    (reply,) = await _fresh(session, reply)
    assert reply.model_parse is not None
    assert reply.model_parse["held"] == reply_kind_pass.REDIRECT_WAITS
    return reply, row


async def _settle(session: AsyncSession) -> int:
    return await reply_kind_pass.settle(session, now=NOW, limit=20)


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
class TestRedirectFirst:
    async def test_the_model_waits_until_the_redirect_is_decided(
        self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(redirect_cfg, "ENABLED", True)
        reply = await _refusal(session, monkeypatch)
        row = await _redirect_row(session, reply, Redirect.PENDING)
        model = Model(_by_text)

        waited = await _run(session, model)

        assert (waited.read, waited.refused, waited.held) == (0, 0, 0)
        assert model.seen == []
        (reply,) = await _fresh(session, reply)
        assert reply.model_parse is None

        row.state = Redirect.NONE  # не просят писать на другой адрес
        await session.commit()
        passed = await _run(session, model)

        assert (passed.read, passed.refused, passed.held) == (1, 1, 0)
        (reply,) = await _fresh(session, reply)
        assert (reply.decision, reply.reviewed_by) == (
            ReplyDecision.REFUSED,
            lead_refusal.MODEL_BY,
        )

    async def test_with_the_redirect_off_the_reply_is_read_at_once(
        self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Выключенная переадресация строку «ждёт» не решит: ответ читается сразу, отказ — удержан."""
        reply, _ = await _held_by_redirect(session, monkeypatch)

        assert reply.reviewed_at is None
        assert reply.model_parse is not None
        assert reply.model_parse["refused"] is False

    async def test_a_held_refusal_is_set_once_the_redirect_ends_without_a_letter(
        self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        reply, row = await _held_by_redirect(session, monkeypatch)
        row.state = Redirect.NONE
        await session.commit()

        assert await _settle(session) == 1

        (reply,) = await _fresh(session, reply)
        assert (reply.decision, reply.reviewed_by) == (
            ReplyDecision.REFUSED,
            lead_refusal.MODEL_BY,
        )
        assert reply.model_parse is not None
        assert (reply.model_parse["refused"], reply.model_parse["held"]) == (True, None)
        assert reply.model_parse["kind"] == "refusal"  # снимок модели — тот же, без нового вызова
        assert reply.model_parse["settled_at"] == NOW.isoformat()
        journal = (
            await session.scalars(
                select(AuditLogModel).where(AuditLogModel.action == AuditAction.LEAD_REFUSED)
            )
        ).all()
        assert [(entry.details or {}).get("когда") for entry in journal] == [
            reply_kind_pass.AFTER_REDIRECT
        ]
        assert (journal[0].details or {})["слова ответа"] == REFUSED_WORDS
        assert await _settle(session) == 0  # второй раз не берётся

    async def test_a_letter_to_the_named_address_keeps_the_refusal_held(
        self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        reply, row = await _held_by_redirect(session, monkeypatch)
        row.state = Redirect.LETTER
        await session.commit()

        assert await _settle(session) == 0

        (reply,) = await _fresh(session, reply)
        assert reply.reviewed_at is None
        assert reply.model_parse is not None
        assert reply.model_parse["held"] == reply_kind_pass.REDIRECT_WAITS

    async def test_another_hold_goes_to_the_snapshot_and_the_reply_is_not_taken_again(
        self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        reply, row = await _held_by_redirect(session, monkeypatch)
        row.state = Redirect.NONE
        await session.execute(
            update(MessageModel)
            .where(MessageModel.thread_id == reply.thread_id)
            .values(step=ANSWER_STEP)
        )
        await session.commit()

        assert await _settle(session) == 0

        (reply,) = await _fresh(session, reply)
        assert reply.reviewed_at is None
        assert reply.model_parse is not None
        assert reply.model_parse["held"] == "мы уже ответили в переписке"
        assert list(await session.scalars(reply_kind_pass.settling())) == []

    async def test_an_unsure_snapshot_is_not_refused(
        self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        reply = await _refusal(session, monkeypatch)
        reply.model_parse = {
            "stage": "advertisers",
            "kind": "refusal",
            "quote": REFUSED_WORDS,
            "confidence": 0.5,
            "refused": False,
            "held": reply_kind_pass.REDIRECT_WAITS,
        }
        await session.commit()

        assert await _settle(session) == 0

        (reply,) = await _fresh(session, reply)
        assert reply.reviewed_at is None
        assert reply.model_parse is not None
        assert reply.model_parse["held"] == UNSURE


@pytest.mark.usefixtures("filled_legal", "hook")
class TestTheJob:
    """Проводка (`workers/reply_kind_jobs.py`): своё подключение к базе, клиент модели — по делу."""

    @pytest.fixture(autouse=True)
    def _wired(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(storage, "DSN", TEST_DSN)
        monkeypatch.setattr(reply_kind_cfg, "ENABLED", True)

    async def test_a_held_refusal_is_settled_without_the_model_client(
        self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        reply, row = await _held_by_redirect(session, monkeypatch)
        row.state = Redirect.NONE
        await session.commit()

        def no_client() -> None:
            raise AssertionError("ждущих ответов нет — клиент модели не нужен")

        monkeypatch.setattr(reply_kind_jobs, "ReplyKindClient", no_client)

        await reply_kind_jobs.run_pass()

        (reply,) = await _fresh(session, reply)
        assert (reply.decision, reply.reviewed_by) == (
            ReplyDecision.REFUSED,
            lead_refusal.MODEL_BY,
        )

    async def test_a_waiting_reply_is_read_by_the_model(
        self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        reply = await _refusal(session, monkeypatch)
        model = Model(_by_text)
        monkeypatch.setattr(reply_kind_jobs, "ReplyKindClient", model.client)

        await reply_kind_jobs.run_pass()

        assert len(model.seen) == 1
        (reply,) = await _fresh(session, reply)
        assert reply.decision == ReplyDecision.REFUSED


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
