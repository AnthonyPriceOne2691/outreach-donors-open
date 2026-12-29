"""Очистка и отправка продаж защищают от писем роботам и служебным ящикам."""

from __future__ import annotations

import pytest
from backend.features.core.domain import MessageStatus
from backend.features.letters.sending import NotWritingError, Sending
from backend.features.sales import cleaning, not_writing, queue
from backend.features.sales.models import LeadStatus, RejectionReason
from sqlalchemy.ext.asyncio import AsyncSession
from tests import test_sales_send_world as w
from tests.test_sales_cleaning import ACME, READY, World, _mail_is_accepted, world
from tests.test_sales_send import _lead_of, _seen, _transports
from tests.test_sales_send_not_writing import JANE, _built

__all__ = ["_mail_is_accepted", "world"]

ROBOTS = (
    "noreply",
    "No.Reply+42",
    "do-not-reply",
    "accounts-noreply",
    "no_reply+tag",
    "noreply-bounces",
    "MAILER-DAEMON",
    "mail.daemon",
    "postmaster.eu",
)
SERVICE = ("abuse", "privacy", "dmca", "spam", "gdpr")
ALLOWED = ("info", "sales", "office", "contact", "abusehelp", "noreplyteam", "mygdpr")


@pytest.mark.parametrize("local", [*ROBOTS, *SERVICE])
async def test_cleaning_rejects_non_buyers_before_dns(
    world: World, monkeypatch: pytest.MonkeyPatch, local: str
) -> None:
    async def unexpected_dns(host: str) -> None:
        pytest.fail(f"Очистка дошла до DNS для служебного адреса на {host}")

    monkeypatch.setattr(cleaning, "mail_route", unexpected_dns)
    await world.lead(f"{local}@{ACME}")
    report = await world.clean()

    [row] = await world.rows()
    assert row.status is LeadStatus.REJECTED
    assert row.reason == RejectionReason.UNUSABLE.value
    assert row.note
    assert any(word in row.note for word in ("робот", "служебный", "ящик", "отдел"))
    assert report.rejected == {"unusable": 1}
    assert (report.verified, report.paid_units, report.ready) == (0, 0, 0)


@pytest.mark.parametrize("local", SERVICE)
async def test_service_name_is_case_insensitive_and_ignores_tag(world: World, local: str) -> None:
    email = f"{local.upper()}+campaign@{ACME}"
    await world.lead(email)
    await world.clean()

    [row] = await world.rows()
    assert row.status is LeadStatus.REJECTED
    assert row.reason == RejectionReason.UNUSABLE.value
    assert row.note
    refusal = not_writing.excluded(email, ACME)
    assert refusal is not None
    assert refusal.words == "служебный ящик — письма покупателю сюда не отправляем"


@pytest.mark.parametrize("local", ALLOWED)
async def test_business_mailboxes_and_similar_names_remain_eligible(
    world: World, local: str
) -> None:
    email = f"{local}@{ACME}"
    await world.lead(email)
    await world.clean()

    assert await world.rows() == [READY]
    assert not_writing.excluded(email, ACME) is None


@pytest.mark.parametrize("local", ["sales+abuse", "info+tag-noreply", "privacy-team", "antispam"])
def test_only_the_name_before_the_tag_is_checked(local: str) -> None:
    assert not_writing.excluded(f"{local}@{ACME}", ACME) is None


@pytest.mark.parametrize("local", ["accounts-noreply", "AbUsE+case", "gdpr"])
async def test_ready_lead_is_excluded_before_model_call(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, local: str
) -> None:
    setup = await w.world(session, monkeypatch)
    await w.lead(session, setup.hypothesis_id, f"{local}@{ACME}")
    model = w.CorridorRewriter()

    report = await queue.build(session, model, hypothesis_id=setup.hypothesis_id, limit=1)

    assert report.prepared == 0
    assert sum(report.waiting.values()) == 1
    assert model.seen == []


@pytest.mark.parametrize(
    ("local", "reason"),
    [
        ("No-Reply+tag", "адрес робота"),
        ("mailer-daemon", "адрес робота"),
        ("ABUSE+case", "служебный ящик"),
        ("privacy", "служебный ящик"),
        ("dmca", "служебный ящик"),
        ("spam", "служебный ящик"),
        ("gdpr", "служебный ящик"),
    ],
)
async def test_already_queued_letter_is_refused_before_transport(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, local: str, reason: str
) -> None:
    setup = await w.world(session, monkeypatch)
    [letter] = await _built(session, setup, JANE)
    lead = await _lead_of(session, letter)
    lead.email = f"{local}@{ACME}"
    await session.flush()
    assert lead.status is LeadStatus.READY
    source = _transports()

    with pytest.raises(NotWritingError, match=reason):
        await Sending(session, source, now=w.NOW).send(letter.id)

    assert _seen(source) == []
    await session.refresh(letter)
    assert letter.status is MessageStatus.QUEUED
