"""Восстановление фактов судьи на временной синтетической копии PostgreSQL."""

from __future__ import annotations

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from backend.features.core.models.advertiser import AdvertiserJudgementModel
from backend.features.crawl.judge_facts import LinkFacts
from backend.features.crawl.judge_normalize import (
    AmbiguousFactsError,
    classify_facts,
    normalize_copy,
)
from backend.features.crawl.judge_rules import RULES_VERSION, advise
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

STAMP = datetime(2026, 9, 12, 8, 30, tzinfo=UTC)


def _examples() -> list[AdvertiserJudgementModel]:
    examples = (
        LinkFacts(disclosure="Реклама", sponsored=True, why="Есть пометка рекламы"),
        LinkFacts(verdict="skip", same_owner=True, why="Общий владелец"),
        LinkFacts(verdict="write", ad_slot=True, link_quote="Место для вашего объявления"),
        LinkFacts(source_of_fact=True, link_quote="Источник сведений об осадках"),
        LinkFacts(
            verdict="unclear",
            second_advice="write",
            second_words="Подтверждённое размещение",
            second_model="synthetic-second",
        ),
        LinkFacts(verdict="", why="Старая строка уже исправлена"),
    )
    rows = []
    for number, facts in enumerate(examples, start=1):
        body = facts.as_json()
        if number in (1, 4):
            del body["verdict"]
        ruled = advise(facts)
        rows.append(
            AdvertiserJudgementModel(
                donor_host="archive.example",
                target_root=f"entry{number}.example",
                context_print=str(number) * 64,
                prompt_version="synthetic-copy",
                prompt_print="a" * 16,
                examples_print="",
                model="synthetic-first",
                rules_version=RULES_VERSION,
                facts=body,
                advice=ruled.advice.value,
                rule=ruled.rule,
                seen=f"Синтетический случай {number}",
                language="ru",
                tokens=number * 10,
                retried=number == 4,
                updated_at=STAMP + timedelta(hours=number),
            )
        )
    return rows


def test_classify_facts_preserves_input() -> None:
    rows = _examples()
    expected = ["fixable", "valid", "valid", "fixable", "valid", "valid"]
    for row, status in zip(rows, expected, strict=True):
        before = deepcopy(row.facts)
        check = classify_facts(row.facts)
        assert check.status == status
        assert check.reason == ""
        assert row.facts == before


@pytest.mark.parametrize(
    "patch",
    [
        {"verdict": None},
        {"verdict": "unknown"},
        {"target_sells": 1},
        {"sponsored": "false"},
        {"second_advice": "skip"},
        {"second_advice": "unknown", "second_words": "", "second_model": ""},
        {"second_advice": "write", "second_words": None, "second_model": ""},
        {"unexpected": True},
    ],
)
def test_classify_rejects_ambiguous_facts(patch: dict[str, Any]) -> None:
    body = LinkFacts().as_json()
    del body["verdict"]
    body.update(patch)
    before = deepcopy(body)
    check = classify_facts(body)
    assert check.status == "ambiguous"
    assert check.reason
    assert body == before


@pytest.mark.parametrize("body", [None, [], {}, {1: True}])
def test_classify_rejects_invalid_shape(body: object) -> None:
    before = deepcopy(body)
    assert classify_facts(body).status == "ambiguous"
    assert body == before


async def _make_copy(session: AsyncSession) -> None:
    session.add_all(_examples())
    await session.flush()
    await session.execute(
        text(
            "CREATE TEMP TABLE judge_copy ON COMMIT DROP AS "
            "SELECT * FROM advertiser_judgements WHERE donor_host = 'archive.example'"
        )
    )


async def _snapshot(session: AsyncSession, *, original: bool = False) -> list[dict[str, Any]]:
    query = (
        "SELECT to_jsonb(j) FROM advertiser_judgements AS j "
        "WHERE donor_host = 'archive.example' ORDER BY target_root"
        if original
        else "SELECT to_jsonb(j) FROM pg_temp.judge_copy AS j ORDER BY target_root"
    )
    return list(await session.scalars(text(query)))


async def _locations(session: AsyncSession) -> dict[int, str]:
    result = await session.execute(text("SELECT id, CAST(ctid AS text) FROM pg_temp.judge_copy"))
    return dict(result.tuples().all())


async def test_null_copy_id_refuses_before_writing(session: AsyncSession) -> None:
    """Пустой номер одной строки исключает исправление всей временной копии."""
    await _make_copy(session)
    original = await _snapshot(session, original=True)
    assert len(original) == 6
    await session.execute(
        text("UPDATE pg_temp.judge_copy SET id = NULL WHERE id = :old"),
        {"old": original[5]["id"]},
    )
    before = await _snapshot(session)
    expected = deepcopy(original)
    expected[5]["id"] = None
    assert before == expected
    assert sum(row["id"] is None for row in before) == 1
    assert len({row["id"] for row in before}) == 6
    assert sum("verdict" not in row["facts"] for row in before) == 2
    query = text("SELECT target_root, CAST(ctid AS text) FROM pg_temp.judge_copy ORDER BY 1")
    locations = (await session.execute(query)).all()

    with pytest.raises(AmbiguousFactsError) as refused:
        await normalize_copy(session)

    assert str(refused.value) == "Неоднозначный номер строки суда"
    assert session.in_transaction()
    assert not session.in_nested_transaction()
    assert await _snapshot(session) == before
    assert (await session.execute(query)).all() == locations
    assert await _snapshot(session, original=True) == original


async def test_duplicate_copy_id_refuses_before_writing(session: AsyncSession) -> None:
    """Две разные строки временной копии получили одинаковый номер."""
    await _make_copy(session)
    original = await _snapshot(session, original=True)
    await session.execute(
        text("UPDATE pg_temp.judge_copy SET id = :duplicate WHERE id = :old"),
        {"duplicate": original[0]["id"], "old": original[5]["id"]},
    )
    before = await _snapshot(session)
    assert len(before) == 6
    assert before[0]["id"] == before[5]["id"]
    assert len({row["id"] for row in before}) == 5
    assert sum("verdict" not in row["facts"] for row in before) == 2
    # При повторе id физические версии строк сверяем по уникальному домену.
    query = text("SELECT target_root, CAST(ctid AS text) FROM pg_temp.judge_copy ORDER BY 1")
    locations = (await session.execute(query)).all()

    with pytest.raises(AmbiguousFactsError) as refused:
        await normalize_copy(session)

    assert str(refused.value) == "Неоднозначный номер строки суда"
    assert await _snapshot(session) == before
    assert (await session.execute(query)).all() == locations
    assert await _snapshot(session, original=True) == original


async def test_changed_copy_ids_roll_back_savepoint(session: AsyncSession) -> None:
    """Временный триггер меняет номер при UPDATE, и RETURNING расходится с планом."""
    await _make_copy(session)
    original = await _snapshot(session, original=True)
    before = await _snapshot(session)
    assert before == original
    assert len(before) == 6
    assert [i for i, row in enumerate(before) if "verdict" not in row["facts"]] == [0, 3]
    locations = await _locations(session)
    await session.execute(
        text(
            "CREATE FUNCTION pg_temp.change_copy_id() RETURNS trigger LANGUAGE plpgsql AS $$ "
            "BEGIN NEW.id := -OLD.id; RETURN NEW; END; $$"
        )
    )
    await session.execute(
        text(
            "CREATE TRIGGER change_copy_id BEFORE UPDATE ON pg_temp.judge_copy "
            "FOR EACH ROW WHEN (OLD.target_root = 'entry4.example') "
            "EXECUTE FUNCTION pg_temp.change_copy_id()"
        )
    )

    with pytest.raises(AmbiguousFactsError) as refused:
        await normalize_copy(session)

    assert str(refused.value) == "Состав временной копии изменился при записи"
    assert session.in_transaction()
    assert not session.in_nested_transaction()
    assert await _snapshot(session) == before
    assert await _locations(session) == locations
    assert await _snapshot(session, original=True) == original


async def test_missing_verdict_is_added_once(session: AsyncSession) -> None:
    await _make_copy(session)
    before = await _snapshot(session)
    assert len(before) == 6
    assert before == await _snapshot(session, original=True)
    assert [i for i, row in enumerate(before) if "verdict" not in row["facts"]] == [0, 3]
    expected = deepcopy(before)
    for index in (0, 3):
        expected[index]["facts"]["verdict"] = ""
    locations = await _locations(session)

    assert await normalize_copy(session) == 2

    after = await _snapshot(session)
    assert after == expected
    assert await _snapshot(session, original=True) == before
    written = await _locations(session)
    assert {key for key in locations if locations[key] != written[key]} == {
        before[0]["id"],
        before[3]["id"],
    }
    for old, new in zip(before, after, strict=True):
        facts = LinkFacts.from_json(new["facts"])
        assert facts is not None
        assert facts == LinkFacts.from_json(old["facts"])
        ruled = advise(facts)
        assert (ruled.advice.value, ruled.rule) == (new["advice"], new["rule"])

    assert await normalize_copy(session) == 0
    assert await _snapshot(session) == expected
    assert await _locations(session) == written
    assert await _snapshot(session, original=True) == before


@pytest.mark.parametrize(
    "patch",
    [
        '{"verdict": null}',
        '{"verdict": "unknown"}',
        '{"target_sells": 1}',
        '{"sponsored": "false"}',
        '{"second_advice": "skip"}',
        '{"unexpected": true}',
    ],
)
async def test_ambiguous_copy_stays_intact(session: AsyncSession, patch: str) -> None:
    await _make_copy(session)
    original = await _snapshot(session, original=True)
    await session.execute(
        text(
            "UPDATE pg_temp.judge_copy SET facts = facts || CAST(:patch AS jsonb) "
            "WHERE target_root = 'entry6.example'"
        ),
        {"patch": patch},
    )
    before = await _snapshot(session)
    assert len(before) == 6
    assert before != original
    assert sum("verdict" not in row["facts"] for row in before) == 2
    locations = await _locations(session)

    with pytest.raises(AmbiguousFactsError):
        await normalize_copy(session)

    assert await _snapshot(session) == before
    assert await _locations(session) == locations
    assert await _snapshot(session, original=True) == original
