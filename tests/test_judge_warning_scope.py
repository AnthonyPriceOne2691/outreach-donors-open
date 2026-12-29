"""Диагностика сохранённых фактов судьи на синтетических строках."""

from __future__ import annotations

import asyncio
import logging
from collections import Counter
from unittest.mock import patch

import pytest
from backend.cli import advertiser_judge as cli
from backend.features.crawl import judge_facts
from backend.features.crawl.judge_facts import LinkFacts, fact_warning_scope
from backend.features.crawl.judge_rules import RULES_VERSION, Advice, Rule
from backend.features.crawl.judge_store import relabel
from sqlalchemy.ext.asyncio import AsyncSession
from tests.test_advertiser_judge import facts_body
from tests.test_advertiser_judge_pass import _advice_and_tables, _args, _by_old_table


def _warnings(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [
        record
        for record in caplog.records
        if record.name == judge_facts.__name__ and record.levelno >= logging.WARNING
    ]


async def test_one_warning_per_pass(
    session: AsyncSession, caplog: pytest.LogCaptureFixture
) -> None:
    """План и запись читают каждую ошибочную строку дважды. Исправная требует записи."""
    missing = _by_old_table("a.example", "skip")
    missing.facts = facts_body(link_quote="private-quote")
    del missing.facts["why"]
    wrong = _by_old_table("b.example", "skip")
    wrong.facts = facts_body(money_anchor="private-value")
    extra = _by_old_table("c.example", "skip")
    extra.facts = facts_body() | {"private-key": "private-body"}
    good = _by_old_table("d.example", "skip")
    del good.facts["verdict"]
    session.add_all([missing, wrong, extra, good])
    await session.flush()
    bad_ids = {missing.id, wrong.id, extra.id}
    await session.commit()
    caplog.set_level(logging.WARNING, logger=judge_facts.__name__)

    with patch.object(LinkFacts, "from_json", wraps=LinkFacts.from_json) as reads:
        code = await cli.run_relabel(session, _args())

    assert code == 0
    numbers = [call.kwargs["row_id"] for call in reads.call_args_list]
    assert Counter(n for n in numbers if n in bad_ids) == dict.fromkeys(bad_ids, 2)
    [warning] = _warnings(caplog)
    assert warning.levelno == logging.WARNING
    assert warning.skipped == 3
    assert warning.reasons == {
        "нет поля «why»": 1,
        "поле «money_anchor» не того типа": 1,
        "лишнее поле": 1,
    }
    assert "private-" not in repr(vars(warning))
    assert ".example" not in repr(vars(warning))
    assert await _advice_and_tables(session) == [
        ("skip", "advertiser-rules-v0"),
        ("skip", "advertiser-rules-v0"),
        ("skip", "advertiser-rules-v0"),
        ("write", RULES_VERSION),
    ]

    caplog.clear()
    assert await cli.run_relabel(session, _args(dry_run=True)) == 0
    [again] = _warnings(caplog)
    assert again.skipped == 3
    assert again.reasons == warning.reasons


async def test_distinct_rows_with_identical_facts_and_clean_pass(
    caplog: pytest.LogCaptureFixture,
) -> None:
    broken = facts_body(target_sells=None)
    async with fact_warning_scope():
        for number in (1, 1, 2):
            assert LinkFacts.from_json(broken, row_id=number) is None
    [warning] = _warnings(caplog)
    assert warning.skipped == 2
    assert warning.reasons == {"поле «target_sells» не того типа": 2}

    caplog.clear()
    async with fact_warning_scope():
        assert LinkFacts.from_json(facts_body(), row_id=1) is not None
    assert _warnings(caplog) == []


async def test_other_row_failure_propagates_and_scope_is_restored(
    session: AsyncSession, caplog: pytest.LogCaptureFixture
) -> None:
    bad = _by_old_table("first.example", "skip")
    bad.facts = facts_body(why=False)
    session.add(bad)
    await session.flush()
    session.add(_by_old_table("second.example", "write"))
    await session.flush()

    def fail(_facts: LinkFacts) -> bool:
        raise RuntimeError("ошибка правила другой строки")

    rules = (Rule("failure", Advice.SKIP, "проверка ошибки", fail),)
    with pytest.raises(RuntimeError, match="ошибка правила другой строки"):
        await relabel(session, rules=rules)

    [warning] = _warnings(caplog)
    assert warning.skipped == 1
    assert warning.reasons == {"поле «why» не того типа": 1}
    caplog.clear()
    assert LinkFacts.from_json([], row_id=bad.id) is None
    [standalone] = _warnings(caplog)
    assert standalone.reasons == {"факты не объект": 1}


async def test_concurrent_passes_keep_separate_counts(caplog: pytest.LogCaptureFixture) -> None:
    async def one(count: int) -> None:
        async with fact_warning_scope():
            for number in range(count):
                assert LinkFacts.from_json([], row_id=number) is None
                await asyncio.sleep(0)

    await asyncio.gather(one(1), one(2))
    warnings = _warnings(caplog)
    assert sorted(record.skipped for record in warnings) == [1, 2]
    for record in warnings:
        assert record.reasons == {"факты не объект": record.skipped}
