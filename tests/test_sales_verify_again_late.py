"""№2705. После 202 и временных отказов окно заканчивается ручной перепроверкой.

Ответы HTTP, DNS и очередь синтетические. Исходы перечитываются из тестовой базы.
Проверяем также данные, по которым отчёт показывает причину и «Повторить сейчас».
"""

from __future__ import annotations

from datetime import timedelta

import httpx
import pytest
from backend.features.sales import cleaning, segment_waits, verify_again, verify_again_jobs
from backend.features.sales.models import LeadStatus, SalesLeadModel
from backend.features.sales.segment_models import Lane, SalesSegmentRunModel, Stage
from backend.features.sales.verifier import ATTEMPTS, HunterVerifier
from tests.test_sales_cleaning import NOW, World
from tests.test_sales_segment_rejudge import site
from tests.test_sales_segment_run import make_run
from tests.test_sales_verify_again import (
    STILL,
    TERM,
    WINDOW,
    Later,
    _mail_is_accepted,
    _script,
    _words,
    later,
    world,
)

__all__ = ["_mail_is_accepted", "later", "world"]

HOST = "bakery.example.test"
EMAIL = f"alex@{HOST}"
EARLIER = NOW - timedelta(days=8)
FAILURE = "провайдер не ответил (HTTP 503)"


async def _previous(world: World) -> tuple[SalesSegmentRunModel, SalesLeadModel]:
    run = await make_run(world.session, world.hypothesis)
    run.stage, run.finished_at = Stage.DONE, NOW - timedelta(hours=1)
    lead = await world.lead(EMAIL)
    lead.verification_status = "hunter:unknown"
    lead.verification_score = 48
    lead.verified_at = EARLIER
    candidate = await site(world.session, run, HOST, lane=Lane.ACCEPT)
    candidate.lead_id = lead.id
    await world.session.commit()
    return run, lead


async def _kept(world: World, lead: SalesLeadModel) -> None:
    await world.session.refresh(lead)
    assert (lead.status, lead.rejection_reason) == (LeadStatus.NEW, None)
    assert (lead.verification_status, lead.verification_score, lead.verified_at) == (
        "hunter:unknown",
        48,
        EARLIER,
    )


@pytest.mark.parametrize("seconds", [0, 1], ids=["at-boundary", "after-boundary"])
async def test_late_503_keeps_the_verdict_and_offers_only_manual_retry(
    world: World, later: Later, seconds: int
) -> None:
    session = world.session
    run, lead = await _previous(world)
    until = NOW + WINDOW
    before = until - timedelta(minutes=2)
    after = until + timedelta(seconds=seconds)
    handler, seen = _script(STILL, STILL, STILL, httpx.Response(503, json={}))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        hunter = HunterVerifier(http, api_key="k-test")
        first = await cleaning.clean(session, hunter, now=NOW)
        assert (first.still_checking, first.again_at, first.paid_units) == (1, NOW + TERM, 0)
        assert len(seen) == 3
        await _kept(world, lead)
        assert (lead.verify_since, lead.verify_again_at) == (NOW, NOW + TERM)
        assert lead.cleaning_note == _words(NOW + TERM, until)
        assert [item[0] for item in later.planned] == [NOW + TERM]

        middle = await verify_again_jobs.again_pass(session, hunter, now=before)
        assert middle is not None
        assert (middle.still_checking, middle.again_at, middle.unverified) == (1, until, 0)
        assert len(seen) == 3 + ATTEMPTS
        await _kept(world, lead)
        assert (lead.verify_since, lead.verify_again_at) == (NOW, until)
        assert lead.cleaning_note == _words(until, until, FAILURE)
        assert await verify_again.plan(session, now=before) is not None
        assert [item[0] for item in later.planned] == [NOW + TERM, until]
        assert await segment_waits.waiting_leads(session, run.id, real=True, now=before) == []
        offers = await segment_waits.run_offers(session, run, real=True, now=before)
        assert all(item.what != segment_waits.CLEANING for item in offers)

        last = await verify_again_jobs.again_pass(session, hunter, now=after)
        assert last is not None
        assert (last.checked, last.unverified, last.still_checking, last.again_at) == (
            1,
            1,
            0,
            None,
        )
        assert (last.rejected_total, last.verified, last.paid_units) == (0, 0, 0)
        await _kept(world, lead)
        assert (lead.verify_since, lead.verify_again_at) == (None, None)
        assert lead.cleaning_note == (
            f"проверка не выполнена: {FAILURE} — "
            "срок автоматической перепроверки истёк, прежний результат сохранён"
        )
        assert await verify_again.next_at(session, after) is None
        assert await verify_again.plan(session, now=after) is None
        assert await verify_again_jobs.again_pass(session, hunter, now=after + TERM) is None
        assert len(seen) == 3 + 2 * ATTEMPTS
        assert all(request.url.params["email"] == EMAIL for request in seen)
        assert [item[0] for item in later.planned] == [NOW + TERM, until]
        assert later.enqueued == []

    rows = await segment_waits.run_waits(session, run, real=True, now=after)
    [row] = [item for item in rows if item.kind == segment_waits.CLEANING]
    assert (row.count, row.at, row.again) == (1, None, True)
    assert row.words == "сервис проверки адреса не ответил — повторите проверку вручную"
    offers = await segment_waits.run_offers(session, run, real=True, now=after)
    [offer] = [item for item in offers if item.what == segment_waits.CLEANING]
    assert (offer.count, offer.searches, offer.checks) == (1, 0, 1)
    manual = await segment_waits.waiting_leads(session, run.id, real=True, now=after, lock=True)
    assert [item.id for item in manual] == [lead.id]


async def test_503_without_a_202_keeps_the_ordinary_wait_group(world: World, later: Later) -> None:
    """Тот же прежний вердикт и отказ сервиса без открытого окна перепроверки."""
    session = world.session
    run, lead = await _previous(world)
    handler, seen = _script(httpx.Response(503, json={}))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        hunter = HunterVerifier(http, api_key="k-test")
        report = await cleaning.clean(session, hunter, now=NOW)

    assert len(seen) == ATTEMPTS
    assert (report.checked, report.unverified, report.still_checking) == (1, 1, 0)
    assert (report.paid_units, report.again_at) == (0, None)
    await _kept(world, lead)
    assert (lead.verify_since, lead.verify_again_at) == (None, None)
    assert lead.cleaning_note == f"проверка не выполнена: {FAILURE}"
    assert await verify_again.next_at(session, NOW) is None
    assert (later.planned, later.enqueued) == ([], [])

    rows = await segment_waits.run_waits(session, run, real=True, now=NOW)
    [row] = [item for item in rows if item.kind == segment_waits.CLEANING]
    assert row == segment_waits.Wait(segment_waits.CLEANING, segment_waits.OTHER, 1)
    offers = await segment_waits.run_offers(session, run, real=True, now=NOW)
    [offer] = [item for item in offers if item.what == segment_waits.CLEANING]
    assert (offer.count, offer.searches, offer.checks) == (1, 0, 1)
    manual = await segment_waits.waiting_leads(session, run.id, real=True, now=NOW, lock=True)
    assert [item.id for item in manual] == [lead.id]
