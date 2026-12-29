"""Английские сведения о компании из двуязычной базы продаж. Без отправки."""

from __future__ import annotations

from backend.features.sales import kb, sender
from backend.features.sales.agent import brief, facts, reading
from backend.features.sales.agent.moves import Cta
from sqlalchemy.ext.asyncio import AsyncSession
from tests.test_sales_agent_brief import CALL
from tests.test_sales_agent_situation import Plug, bills_in_the_journal, llm, talk

__all__ = ["bills_in_the_journal", "llm"]

QUESTION = "Could you tell me about your company and the services you offer?"
COMPANY = "We are an independent website consultancy."
SERVICE = "We review website accessibility and usability."


async def test_company_english_facts(session: AsyncSession, llm: Plug) -> None:
    await sender.save(
        session,
        {"sender_name": "Sales desk", "call_link": CALL},
        author="тест",
        author_id=None,
    )
    for item in (
        kb.entry(kind="brief", language="ru", title="Компания", text="Консультируем команды."),
        kb.entry(kind="service", language="ru", title="Услуги", text="Проверяем сайты."),
        kb.entry(kind="price_policy", language="en", title="Pricing", text="Audits cost $900."),
    ):
        await kb.add(session, item, author="тест", author_id=None)
    company = await kb.add(
        session,
        kb.entry(kind="brief", language="en", title="Company", text=COMPANY),
        author="тест",
        author_id=None,
    )
    service = await kb.add(
        session,
        kb.entry(kind="service", language="en", title="Services", text=SERVICE),
        author="тест",
        author_id=None,
    )
    await session.flush()
    model = llm(situation=[{"situation": "asks_info", "confidence": 0.95, "question": QUESTION}])

    found = await brief.brief(session, talk((False, QUESTION)))

    assert found.skip is None
    assert len(model.sent["situation"]) == 1
    assert found.meta["situation"] == "asks_info"
    assert found.meta["language"] == "en"
    assert found.meta["move"] == "inform"
    assert found.meta["cta"] == "call"
    assert found.meta["kb_ids"] == [company.id, service.id]
    assert found.meta["kb_version"] == await kb.version(session)
    context = facts.read(found.facts)
    assert (context.language, context.move) == ("en", "inform")
    assert context.kb == {
        company.id: f"Company: {COMPANY}",
        service.id: f"Services: {SERVICE}",
    }
    assert all(reading.language_of(text) == "en" for text in context.kb.values())
    assert context.cta == (Cta.CALL, CALL)
    assert context.links == {"call": CALL}
    assert [line for line in found.facts if line.startswith("[cta ")] == [f"[cta call] {CALL}"]
    assert [line for line in found.facts if line.startswith("[link ")] == [f"[link call] {CALL}"]
    assert set(reading.links_in("\n".join(found.facts))) == {CALL}
    assert not any("price_policy" in line for line in found.facts)
    assert not any(reading.amounts_in(line) for line in found.facts)
