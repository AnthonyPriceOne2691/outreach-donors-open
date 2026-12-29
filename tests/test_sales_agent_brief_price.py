"""Цена названной услуги, язык английского черновика и точность ссылок."""

from __future__ import annotations

import pytest
from backend.features.sales import kb
from backend.features.sales.agent import brief, facts, judge_rules, moves, reading
from backend.features.sales.agent.moves import Cta
from backend.features.sales.agent.situation import Label, Situation
from backend.features.sales.models import KbKind
from sqlalchemy.ext.asyncio import AsyncSession
from tests.test_sales_agent_brief import CALL, world
from tests.test_sales_agent_situation import Plug, bills_in_the_journal, llm, talk

__all__ = ["bills_in_the_journal", "llm"]

QUESTION = "How much does the audit cost?"
BOOKING = "https://book.example.test/Team/Slot"
OTHER_PRICE = kb.Fact(1, KbKind.PRICE_POLICY, "en", "Design", "$700", ("design",))
AUDIT_PRICE = kb.Fact(2, KbKind.PRICE_POLICY, "en", "Audit", "$500", ("audit",))


async def test_missing_service_price_stays_out_of_brief(session: AsyncSession, llm: Plug) -> None:
    await world(session)
    service = kb.entry(
        kind="service", language="ru", title="Дизайн", text="Дизайн сайта.", tags=["дизайн"]
    )
    price = kb.entry(
        kind="price_policy", language="ru", title="Аудит", text="Аудит стоит $700.", tags=["аудит"]
    )
    await kb.add(session, service, author="тест", author_id=None)
    other = await kb.add(session, price, author="тест", author_id=None)
    llm(situation=[{"situation": "asks_price", "confidence": 0.95, "tags": ["дизайн"]}])
    question = "Сколько стоит дизайн сайта?"
    found = await brief.brief(session, talk((False, question)))

    assert found.skip is None
    assert found.meta["tags"] == ["дизайн"]
    assert other.id not in found.meta["kb_ids"]
    assert not any("$700" in line for line in found.facts)
    context = facts.read(found.facts)
    assert other.id not in context.kb
    assert context.cta == (Cta.CALL, CALL)
    assert any("Делаем аудит сайтов" in text for text in context.kb.values())
    assert any("Не обещать позиции" in text for text in context.kb.values())
    reasons = judge_rules.foreign_numbers(
        "Дизайн стоит $700.", incoming=question, known=context.kb.values()
    )
    assert any("сумма 700" in reason for reason in reasons)


def _prices(entries: list[kb.Fact], tags: tuple[str, ...]) -> list[kb.Fact]:
    situation = Situation(Label.ASKS_PRICE, tags=tags)
    move = moves.table().move(situation.label)
    return facts.chosen(entries, move=move, situation=situation, language="en")


def test_price_requires_matching_service_tag() -> None:
    untagged = kb.Fact(3, KbKind.PRICE_POLICY, "en", "Other", "$900", ())
    assert _prices([OTHER_PRICE, untagged], ("audit",)) == []
    assert _prices([OTHER_PRICE, AUDIT_PRICE], ("audit",)) == [AUDIT_PRICE]


def test_price_without_tags_keeps_previous_selection() -> None:
    entries = [OTHER_PRICE, AUDIT_PRICE]
    assert _prices(entries, ()) == entries


def test_price_language_fallback_stays_with_requested_service() -> None:
    translated = kb.Fact(3, KbKind.PRICE_POLICY, "ru", "Аудит", "$500", ("audit",))
    assert _prices([OTHER_PRICE, translated], ("audit",)) == [translated]
    assert _prices([translated, AUDIT_PRICE], ("audit",)) == [AUDIT_PRICE]


def test_promised_price_is_filtered_but_case_keeps_fallback() -> None:
    case = kb.Fact(4, KbKind.CASE, "en", "Example", "New design.", ("design",))
    situation = Situation(Label.ASKS_INFO, promised=(KbKind.PRICE_POLICY,), tags=("audit",))
    move = moves.table().move(situation.label)
    selected = facts.chosen([OTHER_PRICE, case], move=move, situation=situation, language="en")
    assert selected == [case]


@pytest.mark.parametrize("word", ["цена", "ё", "Ї"])
def test_english_draft_rejects_even_one_cyrillic_letter(word: str) -> None:
    draft = f"Thank you for your question. We can discuss the {word} today."
    assert reading.language_of(draft) == "en"
    reasons = judge_rules.violations(draft, incoming=QUESTION, context=facts.Context())
    assert len(reasons) == 1
    assert "кириллица" in reasons[0]


def test_language_rule_keeps_links_and_incoming_detection_separate() -> None:
    draft = "Thank you. See https://site.example.test/цена for details."
    assert judge_rules.language_problem(draft, incoming=QUESTION) == []
    assert reading.language_of("Сайт: links?") == "en"
    assert judge_rules.language_problem("Спасибо за вопрос.", incoming="Сколько стоит?") == []


def test_link_path_case_matters_for_allowlist_and_call() -> None:
    changed = "https://book.example.test/team/Slot"
    context = facts.Context(links={"call": BOOKING}, cta=(Cta.CALL, BOOKING))
    assert judge_rules.foreign_links(changed, allowed=[BOOKING])
    assert judge_rules.cta_problems(f"Book a call at {changed}.", context)


def test_domain_case_does_not_change_allowed_link_or_call() -> None:
    equivalent = "HTTPS://WWW.BOOK.EXAMPLE.TEST/Team/Slot/"
    context = facts.Context(links={"call": BOOKING}, cta=(Cta.CALL, BOOKING))
    assert judge_rules.foreign_links(equivalent, allowed=[BOOKING]) == []
    assert judge_rules.cta_problems(f"Book a call at {equivalent}.", context) == []


@pytest.mark.parametrize("suffix", ["?id=Ab", "#Ab", "/Team?key=Ab"])
def test_link_suffix_keeps_case(suffix: str) -> None:
    link = f"https://site.example.test{suffix}"
    assert reading.normalized(link) != reading.normalized(link.lower())


def test_telegram_aliases_keep_the_same_path() -> None:
    assert reading.normalized("@SalesDesk") == reading.normalized("https://T.ME/SalesDesk")
    assert reading.normalized("telegram.me/SalesDesk") == "t.me/SalesDesk"
