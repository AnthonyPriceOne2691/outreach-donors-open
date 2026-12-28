"""Повтор английского ответа о цене после смены подписи. Без отправки."""

from __future__ import annotations

import pytest
from backend.features.agent import drafting
from backend.features.agent.settings import AgentSettingsRepository
from backend.features.core.domain import DraftStatus, MessageStatus, Stage
from backend.features.core.models.outreach import MessageModel
from backend.features.sales import kb, letter, sender
from backend.features.sales.agent import facts, judge_rules, parts, reading
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from tests.test_sales_agent_brief import CALL
from tests.test_sales_agent_situation import Plug, llm
from tests.test_sales_agent_stage import ALLOW, Writer, bills_in_the_journal, sales_on, stored
from tests.test_sales_en_price import BAD, GOOD, OTHER, POLICY, QUESTION
from tests.test_sales_en_signature import ADDRESS, NEW, TAIL
from tests.test_sales_sender_languages import COMMON, EN
from tests.test_sales_stage_mail import sales_world

__all__ = ["bills_in_the_journal", "llm", "sales_on"]

pytestmark = pytest.mark.usefixtures("sales_on", "bills_in_the_journal")


async def _signature(session: AsyncSession, signature: str) -> None:
    fields = EN | {"signature": signature}
    shared = COMMON | {"call_link": CALL, "website": None, "telegram": None}
    await sender.save(
        session, shared | {"languages": {"en": fields}}, author="тест", author_id=None
    )


async def test_price_reply_repeat_has_one_signature(session: AsyncSession, llm: Plug) -> None:
    world = await sales_world(session, status=MessageStatus.SENT)
    world.reply.raw_body = QUESTION
    reply_id = world.reply.id
    await AgentSettingsRepository(session).save(Stage.SALES, parts.DEFAULTS, author="тест")
    await _signature(session, EN["signature"])
    item = kb.entry(kind="price_policy", language="en", title="Pricing", text=POLICY)
    policy = await kb.add(session, item, author="тест", author_id=None)
    policy_id = policy.id
    await session.flush()
    model = llm(situation=[{"situation": "asks_price", "confidence": 0.95}], judge=[ALLOW])
    writer = Writer(BAD, GOOD)

    first = await drafting.draft_answer(session, writer, reply_id)
    assert first.status is DraftStatus.DRAFTED
    initial, corrected = writer.seen
    assert any(not turn.ours and QUESTION in turn.text for turn in initial.turns)
    assert initial.facts == corrected.facts
    assert corrected.previous == BAD
    assert any("сумма 500" in reason for reason in corrected.corrections)
    assert any(OTHER in reason for reason in corrected.corrections)
    context = facts.read(corrected.facts)
    assert (context.language, context.move) == ("en", "price")
    assert context.kb == {policy_id: f"Pricing: {POLICY}"}
    assert context.links == {"call": CALL}

    draft = await stored(session, reply_id)
    assert draft.id == first.draft_id
    assert draft.status is DraftStatus.DRAFTED
    assert draft.meta["situation"] == "asks_price"
    assert draft.meta["language"] == "en"
    assert draft.meta["kb_ids"] == [policy_id]
    assert [attempt["verdict"] for attempt in draft.meta["attempts"]] == ["block", "allow"]
    original = draft.body
    assert original == GOOD
    old = (await sender.read(session)).in_language(draft.meta["language"])
    prepared = letter.answered(original, old)
    assert prepared == f"{GOOD}\n\n{EN['signature']}\n\n{ADDRESS}"
    assert letter.answer_problem(prepared, old) is None

    await _signature(session, NEW)
    repeated = await drafting.draft_answer(session, writer, reply_id)
    assert repeated.skipped == "черновик уже написан"
    assert repeated.notice is None
    assert repeated.tokens == 0
    assert len(writer.seen) == 2
    assert len(model.sent["situation"]) == 1
    assert len(model.sent["judge"]) == 1

    saved = await stored(session, reply_id)
    assert saved.id == first.draft_id
    assert saved.status is DraftStatus.DRAFTED
    assert saved.body == original
    assert saved.meta["language"] == "en"
    assert saved.meta["kb_ids"] == [policy_id]
    current = (await sender.read(session)).in_language(saved.meta["language"])
    assert current.values["call_link"] == CALL
    assert letter.answered(prepared, current) == prepared
    assert letter.answer_problem(prepared, current) is not None
    assert letter.answer_problem(prepared + TAIL, current) is not None

    # Повтор берёт авторский текст из черновика, до добавления блока отправителя.
    rebuilt = letter.answered(saved.body, current)
    assert rebuilt == original + TAIL
    assert rebuilt.count(NEW) == rebuilt.count(ADDRESS) == rebuilt.count(TAIL) == 1
    assert EN["signature"] not in rebuilt
    assert COMMON["signature"] not in rebuilt
    assert COMMON["physical_address"] not in rebuilt
    assert letter.answer_problem(rebuilt, current) is None
    assert letter.answered(rebuilt, current) == rebuilt
    assert reading.language_of(rebuilt) == "en"
    assert reading.links_in(rebuilt) == [CALL]
    assert OTHER not in rebuilt
    assert "$500" not in rebuilt
    assert not reading.amounts_in(rebuilt)
    assert judge_rules.violations(saved.body, incoming=QUESTION, context=context) == []
    assert saved.sent_message_id is None
    outgoing = select(MessageModel.id).where(MessageModel.answers_reply_id == reply_id)
    assert await session.scalar(outgoing) is None
