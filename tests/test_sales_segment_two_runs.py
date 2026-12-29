"""Один домен в двух гипотезах — отдельные попытки поиска и общий адрес."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from backend.features.contacts.ladder import LadderResult
from backend.features.contacts.quality import Candidate as Address
from backend.features.core.domain import ContactSource, ContactStatus
from backend.features.core.models.donor import ContactModel
from backend.features.sales.models import SalesHypothesisModel
from backend.features.sales.segment_models import (
    Lane,
    SalesSegmentCandidateModel,
    SalesSegmentRunModel,
)
from backend.features.sales.segment_queue import SegmentContactQueue
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from tests.test_sales_segment_rejudge import site
from tests.test_sales_segment_run import hypothesis, make_run

HOST = "two-runs.example"
Candidate = SalesSegmentCandidateModel


async def _pair(session: AsyncSession) -> tuple[Candidate, Candidate]:
    first_run = await make_run(session, await hypothesis(session))
    first_hypothesis = await session.get(SalesHypothesisModel, first_run.hypothesis_id)
    assert first_hypothesis is not None
    first_hypothesis.name = "Поиск адреса — первая гипотеза 2759"
    await session.flush()
    second_run = await make_run(session, await hypothesis(session))
    assert first_run.id != second_run.id
    assert first_run.hypothesis_id != second_run.hypothesis_id
    first = await site(
        session,
        first_run,
        HOST,
        lane=Lane.ACCEPT,
        contact_status=ContactStatus.NO_ANSWER,
        contact_tries=3,
        contact_reason="таймаут",
        contact_attempted_at=datetime.now(UTC) - timedelta(days=8),
    )
    second = Candidate(
        run_id=second_run.id,
        hypothesis_id=second_run.hypothesis_id,
        domain_id=first.domain_id,
        lane=Lane.ACCEPT,
        contact_tries=0,
    )
    session.add(second)
    await session.flush()
    assert first.domain_id == second.domain_id
    assert (first.contact_tries, second.contact_tries) == (3, 0)
    return first, second


async def test_last_try_belongs_to_one_run(session: AsyncSession) -> None:
    first, second = await _pair(session)
    old = SegmentContactQueue(session, first.run_id)
    fresh = SegmentContactQueue(session, second.run_id)

    assert await old.last_tries([HOST]) == {HOST}
    assert await fresh.last_tries([HOST]) == set()
    assert await old.last_tries([]) == set()


async def test_fourth_failure_leaves_the_other_run_untouched(session: AsyncSession) -> None:
    first, second = await _pair(session)
    queue = SegmentContactQueue(session, first.run_id)
    result = LadderResult(HOST, ContactStatus.NO_ANSWER, reason="обрыв соединения")

    assert await queue.save([result]) == 0
    await session.refresh(first)
    await session.refresh(second)

    assert (first.contact_status, first.contact_tries) == (ContactStatus.NOT_FOUND, 0)
    assert first.contact_reason == "сдались после 4 проходов без ответа: обрыв соединения"
    assert first.contact_attempted_at is not None
    assert (second.contact_tries, second.contact_status, second.contact_reason) == (0, None, None)
    assert second.contact_attempted_at is None
    assert await SegmentContactQueue(session, second.run_id).pending_hosts() == [HOST]


async def test_first_failure_does_not_inherit_three_attempts(session: AsyncSession) -> None:
    first, second = await _pair(session)
    queue = SegmentContactQueue(session, second.run_id)
    result = LadderResult(HOST, ContactStatus.NO_ANSWER, reason="сайт недоступен")

    assert await queue.save([result]) == 0
    await session.refresh(first)
    await session.refresh(second)

    assert (second.contact_status, second.contact_tries) == (ContactStatus.NO_ANSWER, 1)
    assert second.contact_reason == "сайт недоступен"
    assert (first.contact_status, first.contact_tries) == (ContactStatus.NO_ANSWER, 3)
    assert first.contact_reason == "таймаут"


async def test_save_ignores_a_domain_only_in_another_run(session: AsyncSession) -> None:
    first, second = await _pair(session)
    other_run = await session.get(SalesSegmentRunModel, second.run_id)
    assert other_run is not None
    host = "second-run-only.example"
    attempted = datetime.now(UTC) - timedelta(days=2)
    foreign = await site(
        session,
        other_run,
        host,
        lane=Lane.ACCEPT,
        contact_status=ContactStatus.NO_ANSWER,
        contact_tries=2,
        contact_reason="таймаут второго прогона",
        contact_attempted_at=attempted,
    )
    assert foreign.domain_id != first.domain_id
    assert foreign.run_id == second.run_id
    queue = SegmentContactQueue(session, first.run_id)
    results = [
        LadderResult(host, ContactStatus.NO_ANSWER, reason="чужой исход"),
        LadderResult(HOST, ContactStatus.NO_ANSWER, reason="обрыв соединения"),
    ]

    assert await queue.save(results) == 0
    await session.refresh(foreign)
    await session.refresh(first)

    assert foreign.contact_tries == 2
    assert foreign.contact_status == ContactStatus.NO_ANSWER
    assert foreign.contact_reason == "таймаут второго прогона"
    assert foreign.contact_attempted_at == attempted
    assert (first.contact_status, first.contact_tries) == (ContactStatus.NOT_FOUND, 0)
    assert first.contact_reason == "сдались после 4 проходов без ответа: обрыв соединения"


async def test_found_address_is_shared_by_the_domain(session: AsyncSession) -> None:
    first, second = await _pair(session)
    queue = SegmentContactQueue(session, first.run_id)
    other = SegmentContactQueue(session, second.run_id)
    address = Address(email=f"hello@{HOST}", source=ContactSource.PAGE)
    result = LadderResult(HOST, ContactStatus.FOUND, contact=address)

    assert await other.pending_hosts() == [HOST]
    assert await queue.save([result]) == 1
    await session.refresh(first)
    await session.refresh(second)

    assert first.contact_status == ContactStatus.FOUND
    assert (second.contact_tries, second.contact_status, second.contact_reason) == (0, None, None)
    assert second.contact_attempted_at is None
    stored = await session.scalars(
        select(ContactModel.email).where(ContactModel.domain_id == second.domain_id)
    )
    assert list(stored.all()) == [address.email]
    assert await other.pending_hosts() == []
