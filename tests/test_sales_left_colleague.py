"""№2328. Автоответ об уходе сотрудника не выбирает произвольного коллегу."""

from __future__ import annotations

import pytest
from backend.features.core.domain import ReplyKind, Stage, SuppressionReason
from backend.features.core.models.ops import SuppressionModel
from backend.features.sales.models import LeadSource, SalesHypothesisModel, SalesLeadModel
from sqlalchemy.ext.asyncio import AsyncSession
from tests.test_sales_referral import mail_is_accepted
from tests.test_sales_seam_dead_mailbox import OLGA, _accepted, _leads, _sales, _sent

__all__ = ["mail_is_accepted"]

SECOND = "alex@acme.example.test"
THIRD = "maria@acme.example.test"
LEFT = "Jane has left the company. Please contact "


@pytest.mark.parametrize(
    "addresses",
    [(OLGA, SECOND), (SECOND, OLGA), (THIRD, SECOND, OLGA)],
)
async def test_several_colleagues_wait_in_letter_order(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, addresses: tuple[str, ...]
) -> None:
    first = await _sent(session, monkeypatch)
    before = [lead.id for lead in await _leads(session)]
    got, reply = await _accepted(session, first, LEFT + ", ".join(addresses))
    assert got.kind is ReplyKind.BOUNCE
    sales, model, built = _sales(session)

    handled = await sales.handle(reply.id)
    await session.flush()
    await sales.write_to_referred(handled)

    assert (handled.route, handled.waits, handled.referred) == ("manual", True, None)
    assert handled.reason is not None
    assert "несколько" in handled.reason
    assert ", ".join(addresses) in handled.reason
    assert [lead.id for lead in await _leads(session)] == before
    assert (model.calls, built) == (0, [])
    await session.refresh(reply)
    snapshot = reply.model_parse or {}
    assert snapshot["waits"] is True
    assert snapshot["reason"] == handled.reason


async def _known(session: AsyncSession, *, other: bool, address: str = OLGA) -> None:
    [origin] = await _leads(session)
    hypothesis_id = origin.hypothesis_id
    if other:
        hypothesis = SalesHypothesisModel(name="Другая гипотеза коллеги")
        session.add(hypothesis)
        await session.flush()
        hypothesis_id = hypothesis.id
    session.add(
        SalesLeadModel(
            email=address,
            domain_id=origin.domain_id,
            hypothesis_id=hypothesis_id,
            source=LeadSource.IMPORT,
        )
    )
    await session.flush()


@pytest.mark.parametrize(
    ("case", "words"),
    [("same", "уже лид"), ("other", "другой гипотезы"), ("unsubscribed", "отписался")],
)
@pytest.mark.parametrize("footer", ["", f"\nCompany office: {SECOND}", f"\n-- \n{SECOND}"])
async def test_known_or_unsubscribed_colleague_is_not_replaced(
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    words: str,
    footer: str,
) -> None:
    first = await _sent(session, monkeypatch)
    if case == "unsubscribed":
        session.add(
            SuppressionModel(
                email=OLGA,
                stage=Stage.DONORS,
                reason=SuppressionReason.UNSUBSCRIBED,
            )
        )
        await session.flush()
    else:
        await _known(session, other=case == "other")
    before = [(lead.id, lead.email) for lead in await _leads(session)]
    _, reply = await _accepted(session, first, LEFT + OLGA + footer)
    sales, model, built = _sales(session)

    handled = await sales.handle(reply.id)
    await session.flush()
    await sales.write_to_referred(handled)

    assert (handled.route, handled.waits, handled.referred) == ("manual", True, None)
    assert handled.reason is not None
    assert OLGA in handled.reason
    assert words in handled.reason
    assert [(lead.id, lead.email) for lead in await _leads(session)] == before
    assert (model.calls, built) == (0, [])
    await session.refresh(reply)
    assert (reply.model_parse or {})["reason"] == handled.reason


@pytest.mark.parametrize("unsubscribed", [False, True])
async def test_external_colleague_is_not_replaced_by_company_footer(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, unsubscribed: bool
) -> None:
    first = await _sent(session, monkeypatch)
    address = "colleague@outside.example.test"
    if unsubscribed:
        session.add(SuppressionModel(email=address, reason=SuppressionReason.UNSUBSCRIBED))
        await session.flush()
        expected = "отписался"
    else:
        await _known(session, other=True, address=address)
        expected = "другой гипотезы"
    before = [(lead.id, lead.email) for lead in await _leads(session)]
    text = f"{LEFT}{address}\nCompany office: {SECOND}"
    got, reply = await _accepted(session, first, text)
    assert got.kind is ReplyKind.BOUNCE
    sales, model, built = _sales(session)

    handled = await sales.handle(reply.id)
    await session.flush()
    await sales.write_to_referred(handled)

    assert (handled.route, handled.waits, handled.referred) == ("manual", True, None)
    assert handled.reason is not None
    assert address in handled.reason
    assert expected in handled.reason
    assert [(lead.id, lead.email) for lead in await _leads(session)] == before
    assert (model.calls, built) == (0, [])
    await session.refresh(reply)
    snapshot = reply.model_parse or {}
    assert snapshot["waits"] is True
    assert snapshot["reason"] == handled.reason


async def test_one_new_colleague_survives_service_addresses_and_repetition(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = await _sent(session, monkeypatch)
    text = f"{LEFT}{OLGA}. Again: {OLGA.upper()}. Mail errors: postmaster@acme.example.test"
    _, reply = await _accepted(session, first, text)
    sales, model, built = _sales(session)

    handled = await sales.handle(reply.id)
    await sales.write_to_referred(handled)

    origin, colleague = await _leads(session)
    assert (handled.route, handled.waits) == ("referral", False)
    assert (colleague.email, colleague.source) == (OLGA, LeadSource.REFERRAL)
    assert colleague.hypothesis_id == origin.hypothesis_id
    assert built == [(origin.hypothesis_id, colleague.id)]
    assert model.calls == 0
