"""№2437. Тариф в брифе соответствует услуге и стране лида."""

from __future__ import annotations

from dataclasses import replace

import pytest
from backend.features.sales import kb
from backend.features.sales.agent import brief, facts, judge_rules, moves
from backend.features.sales.agent.situation import Label, Situation
from backend.features.sales.models import KbKind
from sqlalchemy.ext.asyncio import AsyncSession
from tests.test_sales_agent_brief import CALL, world
from tests.test_sales_agent_situation import Plug, bills_in_the_journal, llm, talk

__all__ = ["bills_in_the_journal", "llm"]

PRICE = KbKind.PRICE_POLICY
DE = kb.Fact(1, PRICE, "ru", "Аудит, Германия", "€500", ("аудит", "de"))
US = kb.Fact(2, PRICE, "ru", "Аудит, США", "$700", ("аудит", "us"))
GENERAL = kb.Fact(3, PRICE, "ru", "Аудит", "€600", ("аудит",))
DESIGN = kb.Fact(4, PRICE, "ru", "Дизайн", "€900", ("дизайн", "de"))


def _prices(entries: list[kb.Fact], tags: tuple[str, ...]) -> list[kb.Fact]:
    situation = Situation(Label.ASKS_PRICE, tags=tags)
    move = moves.table().move(situation.label)
    return facts.chosen(entries, move=move, situation=situation, language="ru")


@pytest.mark.parametrize(
    ("entries", "expected"),
    [
        ([US, DE], [DE]),
        ([GENERAL, DE, US, DESIGN], [DE]),
        ([DESIGN, GENERAL, US], [GENERAL]),
        ([US, DESIGN], []),
        ([US], []),
    ],
)
def test_price_requires_service_and_country(
    entries: list[kb.Fact], expected: list[kb.Fact]
) -> None:
    assert _prices(entries, ("аудит", "de")) == expected


def test_unknown_country_preserves_service_selection() -> None:
    assert _prices([US, DE, DESIGN], ("аудит",)) == [US, DE]
    assert _prices([US, DE, DESIGN], ()) == [US, DE, DESIGN]


def test_country_precedes_language_and_recognizes_titles() -> None:
    local = replace(DE, language="en", tags=("аудит",))
    foreign = replace(US, tags=("аудит",))
    assert _prices([foreign, GENERAL, local], ("аудит", "germany")) == [local]
    assert _prices([foreign], ("аудит", "германия")) == []


def test_lead_country_takes_priority_over_model_country() -> None:
    situation = Situation(Label.ASKS_PRICE, tags=("аудит", "us"))
    selected = facts.chosen(
        [US, DE, DESIGN],
        move=moves.table().move(situation.label),
        situation=situation,
        language="ru",
        country="de",
    )
    assert selected == [DE]


def test_promised_price_uses_same_filter_and_preserves_case() -> None:
    case = kb.Fact(5, KbKind.CASE, "ru", "Пример", "Описание", ("аудит",))
    situation = Situation(Label.ASKS_INFO, promised=(PRICE,), tags=("аудит", "de"))
    selected = facts.chosen(
        [US, case], move=moves.table().move(situation.label), situation=situation, language="ru"
    )
    assert selected == [case]


async def test_brief_excludes_foreign_price_from_writer_and_judge(
    session: AsyncSession, llm: Plug
) -> None:
    await world(session)
    ids = {}
    for item in (DE, US, DESIGN):
        entry = kb.entry(
            kind=PRICE.value,
            language=item.language,
            title=item.title,
            text=item.text,
            tags=item.tags,
        )
        row = await kb.add(session, entry, author="тест", author_id=None)
        ids[item.id] = row.id
    llm(situation=[{"situation": "asks_price", "confidence": 0.95, "tags": ["аудит", "de"]}])
    question = "Сколько стоит аудит в Германии?"
    found = await brief.brief(session, talk((False, question)))

    assert found.skip is None
    context = facts.read(found.facts)
    assert ids[DE.id] in found.meta["kb_ids"]
    assert ids[US.id] not in found.meta["kb_ids"]
    assert ids[DESIGN.id] not in found.meta["kb_ids"]
    assert str(ids[US.id]) not in found.meta["kb_titles"]
    assert context.kb[ids[DE.id]] == "Аудит, Германия: €500"
    assert ids[US.id] not in context.kb
    assert ids[DESIGN.id] not in context.kb
    assert not any("$700" in line for line in found.facts)
    assert f"[cta call] {CALL}" in found.facts
    assert judge_rules.foreign_numbers("$700", incoming=question, known=context.kb.values())
    assert judge_rules.foreign_numbers("€500", incoming=question, known=context.kb.values()) == []
