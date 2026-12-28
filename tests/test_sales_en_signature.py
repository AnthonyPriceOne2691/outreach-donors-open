"""Смена английской подписи между сборками писем продаж. Без отправки."""

from __future__ import annotations

from backend.features.letters import compose
from backend.features.sales import chain, chain_text, followup_texts, letter, sender
from sqlalchemy.ext.asyncio import AsyncSession
from tests.test_sales_sender_languages import COMMON, EN

NEW = "Example Team\nPartnerships"
ADDRESS = EN["physical_address"]
TAIL = f"\n\n{NEW}\n\n{ADDRESS}"
REPLY = "Thank you for the details.\n\nTuesday works for us.\n\nBest regards,"


async def _english(session: AsyncSession, signature: str | None) -> sender.Sender:
    fields = EN | {"signature": signature}
    await sender.save(
        session, COMMON | {"languages": {"en": fields}}, author="тест", author_id=None
    )
    return (await sender.read(session)).in_language("en")


def _current(text: str, original: str) -> None:
    assert text == original + TAIL
    assert text.count(TAIL) == text.count(ADDRESS) == text.count(NEW) == 1
    assert EN["signature"] not in text
    assert COMMON["signature"] not in text
    assert COMMON["physical_address"] not in text


async def test_en_first_letter_is_rebuilt_after_signature_change(session: AsyncSession) -> None:
    old = await _english(session, EN["signature"])
    first = chain_text.step_template(
        step=1,
        language="en",
        subject="A question for {{company}}",
        body="[intro] rewrite\nCould we discuss a partnership with {{company}} this week?",
    )
    values = {"company": "Example Studio"}
    body = compose.assemble(letter.rendered(first, values), {}).body
    queued = letter.signed(body, old)
    assert letter.problem(queued, old) is None

    current = await _english(session, NEW)
    assert letter.problem(queued, current) is not None
    rebuilt = letter.signed(compose.assemble(letter.rendered(first, values), {}).body, current)
    _current(rebuilt, "Could we discuss a partnership with Example Studio this week?")
    assert letter.problem(rebuilt, current) is None


async def test_en_kept_followup_uses_new_signature_without_rewriting(session: AsyncSession) -> None:
    old = await _english(session, EN["signature"])
    step = chain_text.step_template(
        step=2, language="en", body="[intro] rewrite\nWould you like to discuss this further?"
    )
    found = chain.Chain("en", None, {2: step})
    original = "Could we revisit the proposal on Tuesday?"
    stored = {"version": found.version, "steps": {"2": {"body": original}}}
    before = followup_texts.choose(stored, found, 2, {}, followup_texts.unbuilt(old))
    assert letter.signed(before.body, old).endswith(f"\n\n{EN['signature']}\n\n{ADDRESS}")

    current = await _english(session, NEW)
    chosen = followup_texts.choose(stored, found, 2, {}, followup_texts.unbuilt(current))
    assert chosen == followup_texts.Chosen(original)
    followup = letter.signed(chosen.body, current)
    _current(followup, original)
    assert letter.problem(followup, current) is None
    assert followup_texts.kept(stored)[2].body == original


async def test_en_reply_rejects_two_identical_current_blocks(session: AsyncSession) -> None:
    current = await _english(session, NEW)
    reply = letter.answered(REPLY, current)
    _current(reply, REPLY)
    assert letter.answer_problem(reply, current) is None

    duplicated = reply + TAIL
    assert duplicated == REPLY + TAIL + TAIL
    assert letter.answer_problem(duplicated, current) == (
        "в конце ответа два блока с физическим адресом — уберите прежний блок из текста"
    )


async def test_en_retry_replaces_the_previous_fallback_block(session: AsyncSession) -> None:
    old = await _english(session, None)
    queued = letter.answered(REPLY, old)
    assert queued == f"{REPLY}\n\n{COMMON['signature']}\n\n{ADDRESS}"

    current = await _english(session, NEW)
    assert letter.answered(queued, current) == queued
    assert letter.answer_problem(queued, current) is not None
    assert letter.answer_problem(queued + TAIL, current) is not None
    retried = letter.answered(REPLY, current)
    _current(retried, REPLY)
    assert letter.answer_problem(retried, current) is None
    assert letter.answered(retried, current) == retried


async def test_en_retry_does_not_guess_signature_boundary_from_shared_suffix(
    session: AsyncSession,
) -> None:
    department = "Former department"
    authored = f"{REPLY}\n\n{department}"
    fallback = await _english(session, None)
    with_authored_department = letter.answered(authored, fallback)
    old = await _english(session, f"{department}\n\n{COMMON['signature']}")
    queued = letter.answered(REPLY, old)
    assert queued == f"{REPLY}\n\n{department}\n\n{COMMON['signature']}\n\n{ADDRESS}"
    assert queued == with_authored_department
    assert letter.answer_problem(queued, old) is None

    current = await _english(session, NEW)
    unchanged = letter.answered(queued, current)
    assert unchanged == queued
    assert letter.answer_problem(unchanged, current) is not None
    assert letter.answer_problem(queued + TAIL, current) is not None

    retried = letter.answered(REPLY, current)
    _current(retried, REPLY)
    assert department not in retried
    assert letter.answer_problem(retried, current) is None
    assert letter.answered(retried, current) == retried

    preserved = letter.answered(authored, current)
    _current(preserved, authored)
    assert preserved.count(department) == 1
    assert letter.answer_problem(preserved, current) is None
    assert letter.answered(preserved, current) == preserved


async def test_en_retry_preserves_authored_text_when_old_signature_is_unknown(
    session: AsyncSession,
) -> None:
    old = await _english(session, EN["signature"] + "\n\nFormer department")
    queued = letter.answered(REPLY, old)
    current = await _english(session, NEW)

    assert letter.answered(queued, current) == queued
    assert letter.answer_problem(queued, current) is not None
    assert letter.answer_problem(queued + TAIL, current) is not None
    retried = letter.answered(REPLY, current)
    _current(retried, REPLY)
    assert letter.answer_problem(retried, current) is None
    assert letter.answered(retried, current) == retried
