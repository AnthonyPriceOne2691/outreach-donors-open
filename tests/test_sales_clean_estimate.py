"""Оценка очистки учитывает последовательные возвраты на свободном домене."""

from __future__ import annotations

import httpx
import pytest
from backend.config import sales as sales_cfg
from backend.features.contacts.mx import MailRoute
from backend.features.sales import clean_jobs, cleaning
from backend.features.sales.hold_words import HELD
from backend.features.sales.models import LeadStatus, RejectionReason, SalesHypothesisModel
from backend.features.sales.verifier import HunterVerifier
from sqlalchemy.ext.asyncio import AsyncSession
from tests.test_sales_cleaning import NOW, World

HOST = "workshop.example.test"
FIRST = f"anna@{HOST}"
SECOND = f"peter@{HOST}"


@pytest.fixture
async def world(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> World:
    async def route(host: str, **_kwargs: object) -> MailRoute:
        return MailRoute.MX

    monkeypatch.setattr(cleaning, "mail_route", route)
    monkeypatch.setattr(sales_cfg, "VERIFIER_MONTH_CAP", "100000")
    owner = SalesHypothesisModel(name="Мастерские")
    session.add(owner)
    await session.flush()
    return World(session, owner)


async def _held(world: World, candidates: list[tuple[str, SalesHypothesisModel]]) -> None:
    previous = await world.hypothesis_named("Прежний держатель")
    holder = await world.lead(
        f"ivan@{HOST}",
        status=LeadStatus.REJECTED,
        hypothesis=previous,
    )
    note = HELD.say(lead=holder.id, hypothesis=previous.name, host=HOST)
    for email, owner in candidates:
        lead = await world.lead(email, status=LeadStatus.REJECTED, hypothesis=owner)
        lead.rejection_reason = RejectionReason.DUPLICATE.value
        lead.cleaning_note = note
    await world.session.flush()


@pytest.mark.parametrize(
    ("first_status", "expected"),
    [("valid", [FIRST]), ("invalid", [FIRST, SECOND])],
    ids=["first-accepted", "first-rejected"],
)
async def test_estimate_covers_all_return_rounds(
    world: World, first_status: str, expected: list[str]
) -> None:
    owner = world.hypothesis
    await _held(world, [(FIRST, owner), (SECOND, owner)])
    before = await world.rows()
    estimate = await clean_jobs.waiting(world.session, owner.id)
    assert estimate.count == 2
    assert await world.rows() == before
    asked: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        email = request.url.params["email"]
        asked.append(email)
        status = first_status if email == FIRST else "valid"
        return httpx.Response(200, json={"data": {"status": status, "score": 97}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as http:
        verifier = HunterVerifier(http, api_key="fixture")
        report = await cleaning.clean(world.session, verifier, hypothesis_id=owner.id, now=NOW)

    assert asked == expected
    assert report.paid_units == len(expected)
    assert report.ready == 1
    assert report.rejected_total == len(expected) - 1


async def test_foreign_return_stops_the_domain_for_this_pass(world: World) -> None:
    owner = world.hypothesis
    other = await world.hypothesis_named("Другая гипотеза")
    await _held(world, [(FIRST, owner), (SECOND, other), (f"olga@{HOST}", owner)])

    assert (await clean_jobs.waiting(world.session, owner.id)).count == 1
    assert (await clean_jobs.waiting(world.session, other.id)).count == 0


async def test_due_and_returned_leads_are_counted_once(world: World) -> None:
    owner = world.hypothesis
    await _held(world, [(FIRST, owner), (SECOND, owner)])
    await world.lead("maria@another.example.test")
    await world.session.flush()

    assert (await clean_jobs.waiting(world.session, owner.id)).count == 3
