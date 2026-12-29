"""Коды исключённых стран проверяются до преобразования регистра."""

from __future__ import annotations

import pytest
from backend.features.sales import hypotheses
from backend.features.sales.hypothesis_countries import checked_codes
from sqlalchemy.ext.asyncio import AsyncSession


async def test_non_ascii_exclusion(session: AsyncSession) -> None:
    hypothesis = await hypotheses.add(session, "Проверка стран", None)
    await hypotheses.edit(session, hypothesis.id, excluded_countries=["DE"])
    await session.flush()

    code = "\u0131L"
    with pytest.raises(hypotheses.BadCountriesError) as refused:
        await hypotheses.edit(
            session,
            hypothesis.id,
            other_countries="accept",
            excluded_countries=["FR", code],
        )

    expected = f"«{code}» — не код страны: нужен двухбуквенный код ISO 3166-1, например DE"
    assert str(refused.value) == expected
    await session.flush()
    await session.refresh(hypothesis)
    assert hypothesis.excluded_countries == ["DE"]
    assert hypothesis.other_countries == "review"


@pytest.mark.parametrize("code", ["il", "IL", "  il  ", " IL "])
def test_ascii_country_letters(code: str) -> None:
    assert checked_codes([code]) == ["IL"]
