"""Повторное чтение решений судьи и независимость сводок пересчёта."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

import pytest
from backend.features.core.domain import Verdict
from backend.features.core.models.advertiser import AdvertiserJudgementModel, CandidateModel
from backend.features.crawl import judge_facts
from backend.features.crawl.judge_facts import LinkFacts
from backend.features.crawl.judge_rules import RULES_VERSION, advise
from backend.features.crawl.judge_store import (
    JUDGEMENT_TTL_DAYS,
    Cohort,
    Row,
    cohort_of,
    known,
    relabel,
    remember,
)
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from tests.test_advertiser_judge import JUDGE_MODEL, facts_body
from tests.test_advertiser_judge_pass import DONOR, _by_old_table, _candidates, _pending
from tests.test_judge_warning_scope import _warnings

TARGET = "roundtrip.example"
CONTEXT = "a" * 64
STAMP = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)


async def _check_cache(session: AsyncSession, cohort: Cohort, facts: LinkFacts) -> None:
    """В последний допустимый момент строка читается, сразу после него срок истёк."""
    expires = STAMP + timedelta(days=JUDGEMENT_TTL_DAYS)
    found = await known(
        session,
        donor_host=DONOR,
        target_root=TARGET,
        context_print=CONTEXT,
        cohort=cohort,
        now=expires,
    )
    assert found is not None
    assert found.facts == facts
    assert found.facts.as_json() == facts.as_json()
    assert (found.advice, found.rule, found.rules_version) == ("write", "promoted", RULES_VERSION)
    assert not found.stale(advise(found.facts))
    expired = await known(
        session,
        donor_host=DONOR,
        target_root=TARGET,
        context_print=CONTEXT,
        cohort=cohort,
        now=expires + timedelta(microseconds=1),
    )
    assert expired is None


async def _check_decision(session: AsyncSession, candidate_id: int) -> None:
    candidate = await session.get(CandidateModel, candidate_id)
    assert candidate is not None
    await session.refresh(candidate)
    assert candidate.verdict == Verdict.PENDING
    assert candidate.confirmed is False
    assert candidate.decided_by == "synthetic-reviewer"
    assert candidate.decided_at == STAMP


async def test_facts_survive_a_round_trip(
    session: AsyncSession, caplog: pytest.LogCaptureFixture
) -> None:
    """Совет судьи и противоположное решение человека сохраняются при пересчёте."""
    [candidate_id] = await _candidates(session, *_pending(TARGET))
    candidate = await session.get(CandidateModel, candidate_id)
    assert candidate is not None
    candidate.confirmed = False
    candidate.decided_by = "synthetic-reviewer"
    candidate.decided_at = STAMP
    cohort = cohort_of(JUDGE_MODEL)
    facts = LinkFacts(**facts_body(), sponsored=True)
    await remember(
        session,
        donor_host=DONOR,
        target_root=TARGET,
        context_print=CONTEXT,
        cohort=cohort,
        row=Row(facts, "Синтетический пример", "ru", None, 123, False),
        moment=STAMP,
    )
    legacy = _by_old_table("legacy.example", "write")
    del legacy.facts["verdict"]
    legacy.rule = "promoted"
    legacy.updated_at = STAMP - timedelta(days=1)
    missing = _by_old_table("missing.example", "skip")
    del missing.facts["why"]
    wrong = _by_old_table("wrong.example", "skip")
    wrong.facts = facts_body(money_anchor=None)
    session.add_all([legacy, missing, wrong])
    await session.flush()
    legacy_id, missing_id, wrong_id = legacy.id, missing.id, wrong.id
    await session.commit()
    session.expire_all()
    await _check_cache(session, cohort, facts)
    await _check_decision(session, candidate_id)
    caplog.set_level(logging.WARNING, logger=judge_facts.__name__)

    # Обновляется только версия таблицы старой строки, её совет и срок прежние.
    assert await relabel(session) == 1
    await session.commit()
    [first] = _warnings(caplog)
    assert first.skipped == 2
    assert first.reasons == {"нет поля «why»": 1, "поле «money_anchor» не того типа": 1}

    caplog.clear()
    assert await relabel(session, ids=[legacy_id, wrong_id]) == 0
    [second] = _warnings(caplog)
    assert second.skipped == 1
    assert second.reasons == {"поле «money_anchor» не того типа": 1}

    caplog.clear()
    assert await relabel(session, ids=[legacy_id]) == 0
    assert _warnings(caplog) == []
    session.expire_all()
    await _check_cache(session, cohort, facts)
    await _check_decision(session, candidate_id)
    rows = (await session.scalars(select(AdvertiserJudgementModel))).all()
    assert len(rows) == 4
    by_target = {row.target_root: row for row in rows}
    current = by_target[TARGET]
    assert current.facts == facts.as_json()
    assert (current.advice, current.rule, current.updated_at) == ("write", "promoted", STAMP)
    assert (current.tokens, current.retried) == (123, False)
    old = by_target["legacy.example"]
    assert old.id == legacy_id
    assert "verdict" not in old.facts
    restored = LinkFacts.from_json(old.facts, row_id=old.id)
    assert restored is not None
    assert restored.verdict == ""
    assert (old.advice, old.rule, old.rules_version) == ("write", "promoted", RULES_VERSION)
    assert old.updated_at == STAMP - timedelta(days=1)
    assert {row.id for row in rows if row.advice == "skip"} == {missing_id, wrong_id}
    assert _warnings(caplog) == []
