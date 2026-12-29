"""Плашка базы знаний предупреждает о разных ценах одной услуги в разных записях."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

import httpx
import pytest
from backend.features.core.models.access import UserModel
from backend.features.sales import kb, kb_gaps
from backend.features.sales.models import KbKind
from sqlalchemy.ext.asyncio import AsyncSession
from tests.conftest import bearer

MakeUser = Callable[..., Awaitable[UserModel]]
SignIn = Callable[..., Awaitable[str]]
WARNING = "Две цены у «аудит»: $500 и $700, агент может назвать любую"


def _price(
    number: int,
    text: str,
    *,
    language: str = "ru",
    tags: tuple[str, ...] = ("аудит",),
    kind: KbKind = KbKind.PRICE_POLICY,
) -> kb.Fact:
    return kb.Fact(number, kind, language, f"Запись {number}", text, tags)


def _lines(facts: list[kb.Fact]) -> list[str]:
    return kb_gaps.lines(kb_gaps.gaps(facts))


def test_two_prices_append_one_warning_and_keep_existing_lines() -> None:
    first = _price(1, "Стоимость $700.", tags=("аудит", "отчёт"))
    second = _price(2, "Стоимость 500 USD.", tags=("анализ", "аудит"))
    previous = _lines([first])
    assert previous
    assert _lines([first, second]) == [*previous, WARNING]
    assert _lines([second, first]) == [*previous, WARNING]
    assert _lines([first, second, _price(3, "US$ 500")]) == [*previous, WARNING]


@pytest.mark.parametrize(
    "other",
    [
        _price(2, "€700"),
        _price(2, "$700", language="en"),
        _price(2, "$700", tags=("дизайн",)),
        _price(2, "$700", tags=()),
        _price(2, "500 USD"),
        _price(2, "700 дней"),
        _price(2, "$700", kind=KbKind.CASE),
        _price(2, "https://agency.example/offer/$700"),
    ],
    ids=["currency", "language", "tag", "untagged", "equal", "number", "kind", "link"],
)
def test_unrelated_or_equal_prices_do_not_warn(other: kb.Fact) -> None:
    lines = _lines([_price(1, "$500"), other])
    assert all(not line.startswith("Две цены") for line in lines)


def test_two_tariffs_in_one_entry_do_not_warn() -> None:
    tariffs = _price(1, "Базовый $500, расширенный $700.")
    assert _lines([tariffs]) == _lines([_price(1, "$500")])


def test_warning_compares_prices_from_distinct_entries_in_either_order() -> None:
    tariffs = _price(1, "Базовый $500, расширенный $900.")
    separate = _price(2, "Стоимость аудита $700.")
    expected = [*_lines([tariffs]), WARNING]
    assert _lines([tariffs, separate]) == expected
    assert _lines([separate, tariffs]) == expected


def test_shared_minimum_can_be_taken_from_another_entry() -> None:
    tariffs = _price(1, "Базовый $500, расширенный $700.")
    separate = _price(2, "Стоимость аудита $500.")
    expected = [*_lines([tariffs]), WARNING]
    assert _lines([tariffs, separate]) == expected
    assert _lines([separate, tariffs]) == expected


def test_currency_and_fractional_amounts_are_preserved() -> None:
    facts = [_price(1, "€500.50"), _price(2, "700 EUR")]
    assert _lines(facts)[-1] == "Две цены у «аудит»: €500.5 и €700, агент может назвать любую"
    facts = [_price(1, "R$ 500"), _price(2, "R$ 700")]
    assert _lines(facts)[-1] == "Две цены у «аудит»: 500 BRL и 700 BRL, агент может назвать любую"


async def test_full_base_shows_conflict_until_second_price_is_disabled(
    client: httpx.AsyncClient, session: AsyncSession, make_user: MakeUser, sign_in: SignIn
) -> None:
    """Даже без пустых разделов экран должен получить непустые gaps и строку плашки."""
    for kind in KbKind:
        for language in ("ru", "en"):
            is_price = kind is KbKind.PRICE_POLICY
            item = kb.entry(
                kind=kind.value,
                language=language,
                title=f"Запись {kind.value}",
                text="Аудит $500." if is_price else "Описание услуги.",
                tags=("Аудит",) if is_price else (),
            )
            await kb.add(session, item, author="тест", author_id=None)
    second = kb.entry(
        kind="price_policy",
        language="ru",
        title="Вторая цена",
        text="Аудит $700.",
        tags=("аудит",),
    )
    row = await kb.add(session, second, author="тест", author_id=None)
    await session.commit()
    await make_user("seller@ours.example.test")
    headers = bearer(await sign_in("seller@ours.example.test"))

    response = await client.get("/api/sales/kb", headers=headers)
    assert response.status_code == 200
    shown = response.json()
    assert shown["gap_lines"] == [WARNING]
    assert [gap["words"] for gap in shown["gaps"]] == [WARNING]
    assert shown["version"] == await kb.version(session)

    await kb.change(session, row.id, {"active": False}, author="тест", author_id=None)
    await session.commit()
    response = await client.get("/api/sales/kb", headers=headers)
    assert response.status_code == 200
    updated = response.json()
    assert updated["gaps"] == []
    assert updated["gap_lines"] == []
    assert updated["active"] == shown["active"] - 1
