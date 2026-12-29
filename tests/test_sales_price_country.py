"""№2437. Тариф в брифе соответствует услуге и стране лида."""

from __future__ import annotations

from dataclasses import replace

import pytest
from backend.features.sales import kb
from backend.features.sales.agent import brief, facts, judge_rules, moves
from backend.features.sales.agent.situation import Label, Situation
from backend.features.sales.models import KbKind, SalesLeadModel, SalesThreadModel
from sqlalchemy.ext.asyncio import AsyncSession
from tests.test_sales_agent_brief import CALL, world
from tests.test_sales_agent_situation import Plug, bills_in_the_journal, llm, talk
from tests.test_sales_handoff_rows import sales_dialog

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


def test_single_country_tag_without_letter_tags() -> None:
    foreign = replace(US, title="Аудит", tags=("us",))
    local = replace(DE, title="Аудит сайта", tags=("de",))
    general = replace(GENERAL, title="Общий тариф", tags=())
    situation = Situation(Label.ASKS_PRICE, tags=())
    move = moves.table().move(situation.label)

    def selected(entries: list[kb.Fact]) -> list[kb.Fact]:
        return facts.chosen(
            entries,
            move=move,
            situation=situation,
            language="ru",
            country="de",
        )

    assert selected([foreign]) == []
    assert selected([foreign, general]) == [general]
    assert selected([foreign, general, local]) == [local]
    assert selected([local]) == [local]
    assert _prices([foreign, general, local], ()) == [foreign, general, local]


@pytest.mark.parametrize("tag", ["us", "сша", "usa", "fr", "франция"])
def test_single_foreign_country_tag_cannot_confirm_itself(tag: str) -> None:
    foreign = replace(US, title="Аудит", tags=(tag,))
    situation = Situation(Label.ASKS_PRICE, tags=(tag,))
    selected = facts.chosen(
        [foreign],
        move=moves.table().move(situation.label),
        situation=situation,
        language="ru",
        country="de",
    )
    assert selected == []


def test_numeric_service_tag_is_not_a_country() -> None:
    general = replace(GENERAL, title="Аудит, B2B", tags=("b2b",))
    foreign = replace(US, tags=("b2b", "us"))
    assert _prices([general, foreign, DESIGN], ("b2b", "de")) == [general]
    assert _prices([general, foreign, DESIGN], ("b2b",)) == [general, foreign]
    situation = Situation(Label.ASKS_PRICE, tags=("b2b",))
    selected = facts.chosen(
        [foreign, general, DESIGN],
        move=moves.table().move(situation.label),
        situation=situation,
        language="ru",
        country="de",
    )
    assert selected == [general]


@pytest.mark.parametrize("tag", ["it", "ai"])
def test_short_service_tag_preserves_prices(tag: str) -> None:
    general = replace(GENERAL, title="Общий тариф", tags=(tag,))
    local = replace(DE, title=f"{tag.upper()}, Германия", tags=(tag, "de"))
    foreign = replace(US, title=f"{tag.upper()}, США", tags=(tag, "us"))
    assert _prices([general, DESIGN], (tag,)) == [general]
    assert _prices([general, foreign, DESIGN], (tag,)) == [general, foreign]
    assert _prices([general, local, foreign, DESIGN], (tag, "de")) == [local]
    situation = Situation(Label.ASKS_PRICE, tags=(tag,))
    move = moves.table().move(situation.label)
    selected = facts.chosen(
        [foreign, general, DESIGN],
        move=move,
        situation=situation,
        language="ru",
        country="de",
    )
    assert selected == [general]
    remaining = facts.chosen(
        [foreign],
        move=move,
        situation=situation,
        language="ru",
        country="de",
    )
    assert remaining == []


def test_short_country_tag_still_filters_another_service() -> None:
    italian = replace(DE, title="Аудит", tags=("аудит", "it"))
    assert _prices([italian, US, GENERAL], ("аудит", "it")) == [italian]
    assert _prices([italian, GENERAL], ("аудит", "de")) == [GENERAL]


def test_country_code_and_service_share_tag_in_same_base() -> None:
    it_service = kb.Fact(6, PRICE, "ru", "IT", "€850", ("it",))
    italian = kb.Fact(7, PRICE, "ru", "Аудит, Италия", "€450", ("аудит", "it"))
    entries = [it_service, US, italian, GENERAL]
    assert _prices(entries, ("аудит", "it")) == [italian]
    assert _prices(entries, ("it", "аудит")) == [italian]
    assert _prices([it_service, US, GENERAL], ("аудит", "it")) == [GENERAL]
    assert _prices([it_service, US], ("аудит", "it")) == []
    assert _prices(entries, ("it",)) == [it_service]


@pytest.mark.parametrize("tag", ["it", "ai"])
def test_short_service_does_not_confirm_country_of_another_service(tag: str) -> None:
    service = kb.Fact(6, PRICE, "ru", tag.upper(), "€850", (tag,))
    foreign = kb.Fact(7, PRICE, "ru", "Аудит", "€450", (tag,))
    situation = Situation(Label.ASKS_PRICE, tags=(tag,))
    move = moves.table().move(situation.label)
    for entries in ([service, foreign], [foreign, service]):
        selected = facts.chosen(
            entries,
            move=move,
            situation=situation,
            language="ru",
            country="de",
        )
        assert selected == [service]


@pytest.mark.parametrize("tag", ["it", "ai"])
def test_local_country_tag_cannot_replace_requested_service(tag: str) -> None:
    service = kb.Fact(6, PRICE, "ru", tag.upper(), "€850", (tag,))
    local_audit = kb.Fact(7, PRICE, "ru", "Аудит", "€450", (tag,))
    situation = Situation(Label.ASKS_PRICE, tags=(tag,))
    move = moves.table().move(situation.label)
    for entries in ([service, local_audit], [local_audit, service]):
        selected = facts.chosen(
            entries,
            move=move,
            situation=situation,
            language="ru",
            country=tag,
        )
        assert selected == [service]


def test_country_precedes_language_and_recognizes_titles() -> None:
    local = replace(DE, language="en", tags=("аудит",))
    foreign = replace(US, tags=("аудит",))
    assert _prices([foreign, GENERAL, local], ("аудит", "germany")) == [local]
    assert _prices([foreign], ("аудит", "германия")) == []


def test_multiple_country_tags_preserve_service_order_until_lead_country_is_known() -> None:
    entries = [US, DESIGN, DE, GENERAL]
    tags = ("аудит", "de", "us")
    assert _prices(entries, tags) == [US, DE, GENERAL]
    situation = Situation(Label.ASKS_PRICE, tags=tags)
    selected = facts.chosen(
        entries,
        move=moves.table().move(situation.label),
        situation=situation,
        language="ru",
        country="de",
    )
    assert selected == [DE]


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


async def _price_world(session: AsyncSession) -> dict[int, int]:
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
    return ids


@pytest.mark.parametrize(("country", "expected", "foreign"), [("de", DE, US), ("us", US, DE)])
async def test_brief_reads_country_from_linked_lead(
    session: AsyncSession, llm: Plug, country: str, expected: kb.Fact, foreign: kb.Fact
) -> None:
    ids = await _price_world(session)
    question = "Сколько стоит аудит?"
    dialog = await sales_dialog(session, text=question)
    thread_id = dialog.reply.thread_id
    assert thread_id == dialog.thread.id
    dialog.lead.country = country
    if await session.get(SalesThreadModel, thread_id) is None:
        session.add(
            SalesThreadModel(
                thread_id=thread_id,
                lead_id=dialog.lead.id,
                language="ru",
                chain_version="chain-000000000000",
            )
        )
    await session.flush()
    thread = await session.get(SalesThreadModel, thread_id, populate_existing=True)
    assert thread is not None
    assert thread.lead_id == dialog.lead.id
    lead = await session.get(SalesLeadModel, thread.lead_id, populate_existing=True)
    assert lead is not None
    assert lead.country == country
    conversation = replace(talk((False, question)), thread_id=thread_id, reply_id=dialog.reply.id)
    llm(situation=[{"situation": "asks_price", "confidence": 0.95, "tags": ["аудит"]}])

    found = await brief.brief(session, conversation)

    assert found.skip is None
    assert found.meta["tags"] == ["аудит"]
    context = facts.read(found.facts)
    assert context.kb[ids[expected.id]] == f"{expected.title}: {expected.text}"
    assert ids[expected.id] in found.meta["kb_ids"]
    assert ids[foreign.id] not in found.meta["kb_ids"]
    assert str(ids[foreign.id]) not in found.meta["kb_titles"]
    assert ids[foreign.id] not in context.kb
    assert ids[DESIGN.id] not in context.kb
    assert all(foreign.text not in line for line in found.facts)


async def test_brief_excludes_foreign_price_from_writer_and_judge(
    session: AsyncSession, llm: Plug
) -> None:
    ids = await _price_world(session)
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
