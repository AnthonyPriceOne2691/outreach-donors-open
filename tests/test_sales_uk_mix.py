"""Язык смешанного ответа определяется по буквам вне ссылки."""

from __future__ import annotations

from backend.features.agent.stages import SkipKind
from backend.features.sales.agent import brief, reading
from sqlalchemy.ext.asyncio import AsyncSession
from tests.test_sales_agent_brief import world
from tests.test_sales_agent_situation import Plug, bills_in_the_journal, llm, talk

__all__ = ["bills_in_the_journal", "llm"]

URL = "https://company.example.test/services/consulting"


async def test_language_without_url(session: AsyncSession, llm: Plug) -> None:
    await world(session)
    model = llm(situation=[{"situation": "asks_info", "confidence": 0.95}])

    # Четыре буквы каждого алфавита. Латиница в ссылке не разрешает ничью.
    tied = "Сайт: link?"
    tied_with_url = f"{tied} {URL}"
    assert reading.without_links(tied_with_url).strip() == tied
    assert reading.language_of(tied) is None
    assert reading.language_of(tied_with_url) is None

    held = await brief.brief(session, talk((False, tied_with_url)))

    assert held.skip is not None
    assert held.skip.kind is SkipKind.HUMAN
    assert "язык письма не определён" in held.skip.reason
    assert held.meta["language"] is None
    assert held.facts == ()
    assert model.sent["situation"] == []

    # Одна дополнительная латинская буква вне ссылки меняет результат.
    latin = "Сайт: links?"
    latin_with_url = f"{latin} {URL}"
    assert reading.language_of(latin) == "en"
    assert reading.language_of(latin_with_url) == "en"

    answered = await brief.brief(session, talk((False, latin_with_url)))

    assert answered.skip is None
    assert answered.meta["language"] == "en"
    assert "[language] en" in answered.facts
    assert len(model.sent["situation"]) == 1
