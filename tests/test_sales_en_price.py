"""Английский вопрос о цене и повтор задачи подготовки черновика без отправки."""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal

import pytest
from backend.features.agent import drafting
from backend.features.agent.settings import AgentSettingsRepository
from backend.features.agent.stages import Brief, Conversation
from backend.features.core.domain import DraftStatus, MessageStatus, Stage
from backend.features.core.models.agent import AgentDraftModel
from backend.features.core.models.outreach import MessageModel
from backend.features.sales import kb, sender
from backend.features.sales.agent import brief, facts, judge_rules, parts, reading
from backend.features.sales.agent.moves import Cta
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from tests.test_sales_agent_brief import CALL
from tests.test_sales_agent_situation import Plug, llm, talk
from tests.test_sales_agent_stage import ALLOW, Writer, bills_in_the_journal, sales_on
from tests.test_sales_stage_mail import sales_world

__all__ = ["bills_in_the_journal", "llm", "sales_on"]

pytestmark = pytest.mark.usefixtures("sales_on", "bills_in_the_journal")

QUESTION = "How much does a website audit cost? Would $500 cover it?"
POLICY = "Discuss pricing on a short call. Do not quote a price by email."
OTHER = "https://other.example.test/quote"
GOOD = f"Thank you for asking about pricing. We can discuss the audit on a short call at {CALL}."
BAD = f"The audit costs $500. See {OTHER} for details. Book a short call at {CALL}."


async def _policy(session: AsyncSession, text: str) -> int:
    await sender.save(
        session,
        {"sender_name": "Sales desk", "call_link": CALL},
        author="тест",
        author_id=None,
    )
    item = kb.entry(kind="price_policy", language="en", title="Pricing", text=text)
    row = await kb.add(session, item, author="тест", author_id=None)
    return row.id


async def test_en_price_question_builds_one_brief_even_on_replay(
    session: AsyncSession, llm: Plug, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = await sales_world(session, status=MessageStatus.SENT)
    world.reply.raw_body = QUESTION
    reply_id = world.reply.id
    await AgentSettingsRepository(session).save(Stage.SALES, parts.DEFAULTS, author="тест")
    policy_id = await _policy(session, POLICY)
    for item in (
        kb.entry(kind="price_policy", language="ru", title="Цены", text="Стоимость от $700."),
        kb.entry(
            kind="price_policy",
            language="en",
            title="Expired",
            text=f"$500 at {OTHER}",
            active=False,
        ),
    ):
        await kb.add(session, item, author="тест", author_id=None)
    await session.flush()
    model = llm(situation=[{"situation": "asks_price", "confidence": 0.95}], judge=[ALLOW])
    writer = Writer(BAD, GOOD)
    stage = drafting.AGENT_STAGES[Stage.SALES]
    built: list[Brief] = []

    async def record(db: AsyncSession, conversation: Conversation) -> Brief:
        result = await stage.brief(db, conversation)
        built.append(result)
        return result

    registry = {**drafting.AGENT_STAGES, Stage.SALES: replace(stage, brief=record)}
    monkeypatch.setattr(drafting, "AGENT_STAGES", registry)
    first = await drafting.draft_answer(session, writer, reply_id)
    assert first.status is DraftStatus.DRAFTED
    repeated = await drafting.draft_answer(session, writer, reply_id)
    assert repeated.skipped == "черновик уже написан"
    assert repeated.notice is None
    assert repeated.tokens == 0

    [found] = built
    assert found.skip is None
    assert found.meta["situation"] == "asks_price"
    assert found.meta["language"] == "en"
    context = facts.read(found.facts)
    assert (context.language, context.move, context.persona) == ("en", "price", "Sales desk")
    assert context.kb == {policy_id: f"Pricing: {POLICY}"}
    assert context.cta == (Cta("call"), CALL)
    assert context.links == {"call": CALL}
    assert set(reading.links_in("\n".join(found.facts))) == {CALL}
    assert not any(reading.amounts_in(line) for line in found.facts)
    assert len(model.sent["situation"]) == 1
    initial, corrected = writer.seen
    assert initial.facts == corrected.facts == found.facts
    assert any(not turn.ours and QUESTION in turn.text for turn in initial.turns)
    assert corrected.previous == BAD
    assert any("сумма 500" in reason for reason in corrected.corrections)
    assert any(OTHER in reason for reason in corrected.corrections)

    query = select(AgentDraftModel).where(AgentDraftModel.reply_id == reply_id)
    [draft] = (await session.scalars(query)).all()
    assert draft.id == first.draft_id
    assert draft.status is DraftStatus.DRAFTED
    assert draft.meta["language"] == "en"
    assert draft.meta["kb_ids"] == [policy_id]
    assert [item["verdict"] for item in draft.meta["attempts"]] == ["block", "allow"]
    assert draft.body == GOOD
    assert reading.language_of(draft.body) == "en"
    assert reading.links_in(draft.body) == [CALL]
    assert not reading.amounts_in(draft.body)
    assert draft.sent_message_id is None
    outgoing = select(MessageModel.id).where(MessageModel.answers_reply_id == reply_id)
    assert await session.scalar(outgoing) is None


@pytest.mark.parametrize("suffix", ["", " for the full package."])
def test_price_ending_exactly_at_fact_limit(suffix: str) -> None:
    assert facts.MAX_FACT_CHARS == 1500
    amount = "$5000"
    prefix = "x" * (1500 - len(amount) - 1) + " "
    complete = prefix + amount
    assert len(complete) == 1500
    result = facts._cut(complete + suffix)
    assert result == complete + ("…" if suffix else "")
    assert reading.amounts_in(result) == {Decimal("5000")}
    assert reading.numbers_in(result) == {Decimal("5000")}


@pytest.mark.parametrize("offset", [0, 1])
def test_price_starting_after_fact_limit(offset: int) -> None:
    assert facts.MAX_FACT_CHARS == 1500
    prefix = "x" * 1499 + " "
    text = prefix + " " * offset + "$5000 for the full package."
    assert text.index("$") == 1500 + offset
    result = facts._cut(text)
    assert result == prefix.rstrip() + "…"
    assert not reading.amounts_in(result)
    assert not reading.numbers_in(result)


@pytest.mark.parametrize("amount", ["$5000", "$1,250", "$1 250", "$1\u202f250", "$50.75"])
def test_price_crossing_fact_limit_leaves_no_partial_number(amount: str) -> None:
    assert facts.MAX_FACT_CHARS == 1500
    prefix = "x" * (1500 - len(amount)) + " "
    text = prefix + amount
    assert len(text) == 1501
    assert text[:1500].endswith(amount[:-1])
    result = facts._cut(text)
    assert result == prefix.rstrip() + "…"
    assert not reading.amounts_in(result)
    assert not reading.numbers_in(result)


@pytest.mark.parametrize("amount", ["£1\u2019250", "$1  250"], ids=["apostrophe", "double-space"])
def test_grouped_price_is_removed_at_every_internal_cut(amount: str) -> None:
    """Разрыв внутри группы тысяч не должен разрешать судье цену в одну единицу."""
    assert facts.MAX_FACT_CHARS == 1500
    for split in range(1, len(amount)):
        prefix = "x" * (1500 - split - 1) + " "
        text = prefix + amount
        assert text[:1500] == prefix + amount[:split]
        result = facts._cut(text)
        assert result == prefix.rstrip() + "…"
        assert not reading.amounts_in(result)
        assert not reading.numbers_in(result)


async def test_en_price_cut_does_not_authorize_a_partial_amount(
    session: AsyncSession, llm: Plug
) -> None:
    prefix = "Details. " * ((facts.MAX_FACT_CHARS - 4) // 9)
    prefix += "x" * (facts.MAX_FACT_CHARS - 5 - len(prefix)) + " "
    text = prefix + "$5000 for the complete package."
    limit = facts.MAX_FACT_CHARS
    assert text[:limit].endswith("$500")
    policy_id = await _policy(session, text)
    llm(situation=[{"situation": "asks_price", "confidence": 0.95}])
    found = await brief.brief(session, talk((False, QUESTION)))

    assert found.skip is None
    context = facts.read(found.facts)
    assert context.kb == {policy_id: f"Pricing: {prefix.rstrip()}…"}
    assert not reading.amounts_in(context.kb[policy_id])
    reasons = judge_rules.foreign_numbers(
        "It costs $500.", incoming=QUESTION, known=context.kb.values()
    )
    assert any("сумма 500" in reason for reason in reasons)


async def test_en_price_cut_keeps_previous_line(session: AsyncSession, llm: Plug) -> None:
    limit = facts.MAX_FACT_CHARS
    first_line = " Base fee $750".rjust(limit - len("\n50"), "x")
    text = first_line + "\n500 units per package."
    assert text[:limit].endswith("$750\n50")
    policy_id = await _policy(session, text)
    llm(situation=[{"situation": "asks_price", "confidence": 0.95}])
    found = await brief.brief(session, talk((False, QUESTION)))

    assert found.skip is None
    context = facts.read(found.facts)
    assert context.kb == {policy_id: f"Pricing: {first_line}…"}
    assert reading.amounts_in(context.kb[policy_id]) == {Decimal("750")}
    assert reading.numbers_in(context.kb[policy_id]) == {Decimal("750")}
