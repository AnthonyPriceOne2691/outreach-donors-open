"""Строка 52. Границы записи фактов и планирования второго круга судьи."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from backend.config import llm as llm_cfg
from backend.features.core.models.advertiser import AdvertiserJudgementModel
from backend.features.crawl import judge_second
from backend.features.crawl.judge_facts import LinkFacts
from backend.features.crawl.judge_normalize import AmbiguousFactsError, normalize_copy
from backend.features.crawl.judge_pass import plan_pass
from backend.features.crawl.judge_rules import CARD_FACT
from backend.features.crawl.judge_store import Row, catalog_donors, cohort_of, remember
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession
from tests import test_advertiser_judge_catalog as catalog
from tests import test_advertiser_judge_pass as passes
from tests import test_judge_legacy_copy as legacy


async def test_boolean_id_refuses_before_update(session: AsyncSession) -> None:
    """Поломка — isinstance(True, int) разрешает запись по логическому номеру."""
    await legacy._make_copy(session)
    original = await legacy._snapshot(session, original=True)
    await session.execute(
        text("DELETE FROM pg_temp.judge_copy WHERE target_root != 'entry1.example'")
    )
    await session.execute(
        text("ALTER TABLE pg_temp.judge_copy ALTER COLUMN id TYPE boolean USING true")
    )
    before = await legacy._snapshot(session)
    assert len(before) == 1
    assert before[0]["id"] is True
    assert "verdict" not in before[0]["facts"]

    with pytest.raises(AmbiguousFactsError, match="Неоднозначный номер"):
        await normalize_copy(session)

    assert await legacy._snapshot(session) == before
    assert await legacy._snapshot(session, original=True) == original


async def test_duplicate_returning_rolls_back_copy(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Поломка — преобразование RETURNING в множество скрывает лишнюю запись."""
    await legacy._make_copy(session)
    before = await legacy._snapshot(session)
    original = await legacy._snapshot(session, original=True)
    real_scalars = session.scalars
    returned: list[int] = []

    async def insert_duplicate(statement: Any) -> Any:
        # Между чтением и UPDATE добавляем строку с тем же номером в той же сессии.
        await session.execute(
            text(
                "INSERT INTO pg_temp.judge_copy SELECT * FROM pg_temp.judge_copy "
                "WHERE target_root = 'entry1.example'"
            )
        )
        result = await real_scalars(statement)
        returned.extend(result.all())
        return returned

    with monkeypatch.context() as patch:
        patch.setattr(session, "scalars", insert_duplicate)
        with pytest.raises(AmbiguousFactsError, match="Состав временной копии"):
            await normalize_copy(session)

    assert len(returned) == 3
    assert set(returned) == {before[0]["id"], before[3]["id"]}
    assert session.in_transaction()
    assert not session.in_nested_transaction()
    assert await legacy._snapshot(session) == before
    assert await legacy._snapshot(session, original=True) == original


async def test_text_true_does_not_make_a_catalog(session: AsyncSession) -> None:
    """Поломка — извлечение текста JSON приравнивает строку true к булеву признаку."""
    cards = catalog._pairs(catalog.CATALOG, catalog.CARD, 14)
    cards[-1].facts = {**cards[-1].facts, CARD_FACT: "true"}
    session.add_all([*cards, *catalog._pairs(catalog.CATALOG, catalog.AD, 6, name="ad")])
    await session.flush()
    cohort = cohort_of(catalog.MODEL)
    assert catalog.CATALOG not in await catalog_donors(session, cohort)

    cards[-1].facts = {**cards[-1].facts, CARD_FACT: True}
    await session.flush()
    assert catalog.CATALOG in await catalog_donors(session, cohort)


async def test_late_upsert_keeps_newer_judgement(session: AsyncSession) -> None:
    """Поломка — безусловный UPSERT затирает свежие факты и отодвигает срок назад."""
    fresh = Row(LinkFacts(verdict="skip", same_owner=True), "fresh", "ru", None, 123, False)
    late = Row(LinkFacts(verdict="write", ad_slot=True), "late", "en", None, 456, True)
    for row, moment in ((fresh, catalog.NOW), (late, catalog.NOW - timedelta(seconds=1))):
        await remember(
            session,
            donor_host="paper.example",
            target_root="shop.example",
            context_print="a" * 64,
            cohort=cohort_of(catalog.MODEL),
            row=row,
            moment=moment,
        )
    found = await session.execute(
        select(AdvertiserJudgementModel).where(
            AdvertiserJudgementModel.donor_host == "paper.example"
        )
    )
    saved = found.scalar_one()
    assert saved.facts == fresh.facts.as_json()
    assert saved.updated_at == catalog.NOW
    assert (saved.seen, saved.language, saved.tokens, saved.retried) == ("fresh", "ru", 123, False)


async def _waiting(session: AsyncSession, monkeypatch: pytest.MonkeyPatch, target: str) -> None:
    monkeypatch.setattr(llm_cfg, "ADVERTISER_JUDGE_MODEL", catalog.MODEL)
    monkeypatch.setattr(llm_cfg, "ADVERTISER_JUDGE_SECOND_MODEL", "gpt-5")
    session.add(catalog._row(passes.DONOR, target, catalog.DISPUTE, said=("unclear", "disagree")))
    await session.flush()


async def test_waiting_only_costs_the_second_round(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Поломка — включение ожидающей пары в цену уже оплаченного первого круга."""
    target = passes.SAMPLE[0]
    ids = await passes._candidates(session, *passes._pending(target))
    await _waiting(session, monkeypatch, target)
    plan = await plan_pass(session, now=catalog.NOW)
    assert plan.ids == ids
    assert plan.second is not None
    assert plan.second.waiting == 1
    assert plan.per_case == 100
    assert plan.tokens == plan.second.tokens == judge_second.FALLBACK_TOKENS


@pytest.mark.parametrize("waiting_index", [0, 1])
async def test_donor_cap_counts_new_cases_only_with_waiting(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, waiting_index: int
) -> None:
    """Поломка — общий счётчик вытесняет ожидающую пару или отнимает место у новой."""
    targets = passes.SAMPLE[:3]
    ids = await passes._candidates(session, *passes._pending(*targets))
    await _waiting(session, monkeypatch, targets[waiting_index])
    plan = await plan_pass(session, per_donor=1, now=catalog.NOW)
    assert plan.ids == ids[:2]
    assert plan.donors == 1
    assert plan.by_verdict == {"pending": 2}
    assert plan.second is not None
    assert plan.second.waiting == 1
    assert plan.tokens == plan.per_case + plan.second.tokens

    limited = await plan_pass(session, per_donor=1, limit=1, now=catalog.NOW)
    assert limited.ids == ids[:1]
