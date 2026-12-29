"""Границы правил судьи продаж для скидок, призывов и пересказа чисел."""

from __future__ import annotations

import pytest
from backend.features.agent.stages import VerdictKind
from backend.features.sales.agent import facts, judge, judge_cta, judge_rules, judge_theirs
from tests.test_sales_agent_judge import LINES, check
from tests.test_sales_agent_judge_rules import CALL
from tests.test_sales_agent_situation import Plug, llm

__all__ = ["llm"]

QUESTION = "Дадите скидку 15 %?"
INVITE = f"Детали обсудим на созвоне: {CALL}."
LETTER = "У нас 3 магазина. У нас 7 складов."


@pytest.mark.parametrize(
    "offer",
    [
        "Дадим 15 %.",
        "Предоставим скидку 15%.",
        "Скидка составит 15 процентов.",
        "15 % скидки на аудит.",
        "We offer 15% off.",
    ],
)
def test_discount_requires_knowledge_base_support(offer: str) -> None:
    for records in ((), ("15 магазинов",), ("Рост 15%",), ("Скидка 10%",)):
        reasons = judge_rules.foreign_numbers(offer, incoming=QUESTION, known=iter(records))
        assert len(reasons) == 1
        assert reasons[0].startswith("скидка 15 % не из базы")
    assert judge_rules.foreign_numbers(offer, incoming="", known=["Скидка 15 %"]) == []


def test_discount_question_is_not_an_offer() -> None:
    for quote in ("Вы спросили про 15 %.", "Вы спросили про скидку 15%."):
        assert judge_rules.foreign_numbers(quote, incoming=QUESTION, known=[]) == []
        draft = f"{quote} Дадим 15 %."
        assert judge_rules.foreign_numbers(draft, incoming=QUESTION, known=[])
    assert judge_rules.foreign_numbers("Вы спросили про 20 %.", incoming=QUESTION, known=[])


def test_discount_is_bound_to_its_own_percentage() -> None:
    records = ["Скидка 10%. Рост трафика 15%."]
    draft = "Скидка 15 %."
    assert judge_rules.foreign_numbers(draft, incoming=QUESTION, known=records)
    assert judge_rules.foreign_numbers("Дадим 2,5 %.", incoming="", known=["Скидка 2.5%."]) == []
    link = "https://agency.example/discount/15%"
    assert judge_rules.foreign_numbers(link, incoming="", known=[]) == []
    assert judge_rules.foreign_numbers(draft, incoming=QUESTION, known=[link])


@pytest.mark.parametrize(
    "record",
    [
        "Рост трафика 15 % и скидка 10 %.",
        "Скидка 10 % и рост трафика 15 %.",
        "15 % роста и 10 % скидки.",
        "10 % скидки и 15 % роста.",
        "Traffic growth of 15% and a discount of 10%.",
        "10% off and 15% growth.",
    ],
)
def test_growth_cannot_authorize_a_discount(record: str) -> None:
    reasons = judge_rules.foreign_numbers("Дадим 15 %.", incoming=QUESTION, known=[record])
    assert len(reasons) == 1
    assert reasons[0].startswith("скидка 15 % не из базы")
    assert judge_rules.foreign_numbers("Дадим 10 %.", incoming="", known=[record]) == []


@pytest.mark.parametrize(
    "record",
    [
        "При росте трафика на 15 % дадим скидку 10 %.",
        "При росте на 15 % предоставим скидку в размере 10 %.",
        "При росте на 15 % скидка составит 10 %.",
        "Скидка 10 % при росте на 15 %.",
        "10 % скидки при росте трафика на 15 %.",
        "With 15% growth we offer a discount of 10%.",
        "We offer 10% off with 15% growth.",
    ],
)
def test_growth_condition_without_conjunction_is_not_a_discount(record: str) -> None:
    reasons = judge_rules.foreign_numbers("Дадим 15 %.", incoming=QUESTION, known=[record])
    assert len(reasons) == 1
    assert reasons[0].startswith("скидка 15 % не из базы")
    assert judge_rules.foreign_numbers("Дадим 10 %.", incoming="", known=[record]) == []
    assert judge_rules.foreign_numbers("Рост на 15 %.", incoming="", known=[record]) == []


@pytest.mark.parametrize("relation", ["составляет", "на", "до", "в размере"])
def test_discount_word_belongs_to_the_following_percentage(relation: str) -> None:
    record = f"При росте на 15 % скидка {relation} 10 %."
    reasons = judge_rules.foreign_numbers("Дадим 15 %.", incoming=QUESTION, known=[record])
    assert len(reasons) == 1
    assert reasons[0].startswith("скидка 15 % не из базы")
    assert judge_rules.foreign_numbers("Дадим 10 %.", incoming="", known=[record]) == []


@pytest.mark.parametrize(
    "record",
    ["Вы спросили про скидку 15 %.", "You asked about a discount of 15%."],
)
def test_question_in_record_cannot_authorize_discount(record: str) -> None:
    reasons = judge_rules.foreign_numbers("Дадим 15 %.", incoming=QUESTION, known=[record])
    assert len(reasons) == 1
    assert reasons[0].startswith("скидка 15 % не из базы")
    records = [record, "Скидка составляет 15 %."]
    assert judge_rules.foreign_numbers("Дадим 15 %.", incoming=QUESTION, known=records) == []


async def test_discount_blocks_before_model(llm: Plug) -> None:
    model = llm(judge=[{"claims": [], "promises": [], "tone": {"ok": True, "problem": ""}}])
    verdict = await judge.verdict(check(f"Дадим 15 %. {INVITE}", letter=QUESTION))
    assert verdict.kind is VerdictKind.BLOCK
    assert verdict.reasons[0].startswith("скидка 15 %")
    assert model.sent["judge"] == []


@pytest.mark.parametrize("condition", ["без доплаты", "без переплат"])
async def test_payment_condition_stays_a_claim(llm: Plug, condition: str) -> None:
    sentence = f"Аудит {condition} на созвоне: {CALL}."
    context = facts.read(LINES)
    assert judge_cta.bare(INVITE, context) == INVITE
    assert judge_cta.bare(sentence, context) is None
    claims = [{"quote": sentence, "kb": []}]
    llm(judge=[{"claims": claims, "promises": [], "tone": {"ok": True, "problem": ""}}])
    verdict = await judge.verdict(check(f"Спасибо за вопрос. {sentence}", letter=QUESTION))
    assert verdict.kind is VerdictKind.BLOCK
    assert verdict.reasons[0].startswith("утверждение без опоры на базу")


@pytest.mark.parametrize(
    ("letter", "correct", "wrong"),
    [
        (LETTER, "Ваши 3 магазина.", "Ваши 7 магазинов."),
        ("У нас 3 магазина и 7 складов.", "Ваши 3 магазина.", "Ваши 7 магазинов."),
        ("У нас 3 точки. У нас 7 витрин.", "Ваши 3 точки.", "Ваши 7 точки."),
        ("We run 3 online stores. We have 7 warehouses.", "Your 3 stores.", "Your 7 stores."),
        ("We run 3 stores. We have 7 warehouses.", "Your 7 warehouses.", "Your 3 warehouses."),
    ],
)
def test_number_keeps_its_subject(letter: str, correct: str, wrong: str) -> None:
    assert judge_theirs.about_them(correct, letter) == (correct,)
    assert judge_theirs.about_them(wrong, letter) == ()


def test_repeated_number_cannot_borrow_another_subject() -> None:
    letter = "We have 3 stores. We have 7 warehouses."
    assert judge_theirs.about_them("Your 3 stores and 3 warehouses.", letter) == ()
    assert judge_theirs.about_them("Your 3 stores and 7 warehouses.", letter)
    assert judge_theirs.about_them("Your stores: 7.", letter) == ()


@pytest.mark.parametrize(("count", "kind"), [(3, VerdictKind.ALLOW), (7, VerdictKind.BLOCK)])
async def test_judge_keeps_wrong_count_claim(llm: Plug, count: int, kind: VerdictKind) -> None:
    letter = "We run 3 stores. We have 7 warehouses."
    sentence = f"Thank you for the details about your {count} stores."
    claims = [{"quote": sentence, "kb": []}]
    llm(judge=[{"claims": claims, "promises": [], "tone": {"ok": True, "problem": ""}}])
    draft = f"{sentence} We can discuss the details on a call: {CALL}."
    verdict = await judge.verdict(check(draft, letter=letter))
    assert verdict.kind is kind
    if kind is VerdictKind.BLOCK:
        assert verdict.reasons[0].startswith("утверждение без опоры на базу")
    else:
        assert verdict.reasons == ()
