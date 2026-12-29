"""Поиск адресов платит провайдеру — и журнал расхода это видит.

До 04.10.2026 платная ступень лестницы (Hunter) в журнал не писалась: на
вопрос «сколько запросов ушло на поиск» отвечала только квота в кабинете
провайдера, без разбивки по проходам. Проверяется на настоящей базе: запрос,
который провайдер принял, — строка журнала под Hunter; отказ провайдера
(квота, закрытая учётка) запросом не считается.
"""

from __future__ import annotations

import httpx
import pytest
from backend.features.contacts import address_check
from backend.features.contacts.provider import ProviderLostError, ProviderQuotaError
from backend.features.contacts.search import CONTACTS_OPERATION, search_contacts
from backend.features.core.domain import Stage, UsageProvider
from backend.features.core.models.ops import (
    USAGE_ESTIMATED,
    USAGE_FACT,
    HunterCapModel,
    UsageRecordModel,
)
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from tests.conftest import make_donor
from tests.test_address_check_build import FakeVerifier, _add_address
from tests.test_contacts_no_answer import NOTHING, Paid, Site, _mx_is_fine

__all__ = ["_mx_is_fine"]  # почта у доменов есть — иначе спуск до платной ступени не дойдёт


class Refusing(Paid):
    """Провайдер, у которого кончилась квота: отказ, а не «не нашли»."""

    async def find_emails(self, host: str) -> list:  # type: ignore[type-arg]
        self.calls.append(host)
        raise ProviderQuotaError("квота исчерпана")


async def _search(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, provider: Paid, *hosts: str
) -> None:
    async def paid_step(_http: httpx.AsyncClient, _report: object) -> Paid:
        return provider

    site = Site({"/": NOTHING})
    monkeypatch.setattr("backend.features.contacts.search.paid_step", paid_step)
    # Платная ступень доноров — только флагом (решение 12.10.2026), здесь она включена.
    monkeypatch.setattr("backend.config.contacts.PAID_SEARCH_ENABLED", True)
    monkeypatch.setattr(
        "backend.features.contacts.search.guarded_client",
        lambda **_kw: httpx.AsyncClient(transport=httpx.MockTransport(site)),
    )
    for host in hosts:
        await make_donor(session, host)
    await search_contacts(session, limit=10)


async def _journal(session: AsyncSession) -> tuple[int | None, set[UsageProvider]]:
    units = await session.scalar(
        select(func.sum(UsageRecordModel.units)).where(
            UsageRecordModel.operation == CONTACTS_OPERATION
        )
    )
    providers = set(
        (
            await session.scalars(
                select(UsageRecordModel.provider).where(
                    UsageRecordModel.operation == CONTACTS_OPERATION
                )
            )
        ).all()
    )
    return units, providers


async def test_each_accepted_provider_call_is_journaled_under_hunter(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    paid = Paid()

    await _search(session, monkeypatch, paid, "one.example.test", "two.example.test")

    assert len(paid.calls) == 2  # сайты без адресов — оба дошли до платной ступени
    assert await _journal(session) == (2, {UsageProvider.HUNTER})


async def test_provider_refusal_is_not_a_paid_call(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    refusing = Refusing()

    await _search(session, monkeypatch, refusing, "one.example.test")

    assert refusing.calls  # ступень дошла до провайдера
    assert await _journal(session) == (None, set())


async def _verification_spend(session: AsyncSession) -> list[tuple[int | None, str]]:
    rows = await session.scalars(
        select(UsageRecordModel)
        .where(UsageRecordModel.operation == address_check.OPERATION)
        .order_by(UsageRecordModel.id)
    )
    return [(row.units, row.state) for row in rows]


async def _checker(
    session: AsyncSession, verifier: FakeVerifier, cap: int
) -> address_check.Checker:
    session.add(HunterCapModel(verify_cap=cap))
    await session.flush()
    return address_check.Checker(session, verifier, stage=Stage.DONORS)


async def test_duplicate_contact_is_verified_and_charged_once(session: AsyncSession) -> None:
    domain = await make_donor(session, "duplicate.example.test")
    contact = await _add_address(session, domain, "editor@duplicate.example.test")
    verifier = FakeVerifier()
    checker = await _checker(session, verifier, cap=10)

    result = await checker.check([contact.id, contact.id])

    assert verifier.asked == [contact.email]
    assert result == {contact.id: address_check.Checked(address_check.Kind.VALID)}
    assert await _verification_spend(session) == [(1, USAGE_FACT)]


async def test_duplicate_fits_the_last_available_check(session: AsyncSession) -> None:
    domain = await make_donor(session, "last.example.test")
    contact = await _add_address(session, domain, "editor@last.example.test")
    verifier = FakeVerifier()
    checker = await _checker(session, verifier, cap=1)

    result = await checker.check([contact.id, contact.id])

    assert verifier.asked == [contact.email]
    assert checker.stopped is None
    assert result == {contact.id: address_check.Checked(address_check.Kind.VALID)}
    assert await _verification_spend(session) == [(1, USAGE_FACT)]


async def test_duplicates_keep_first_seen_order_under_cap(session: AsyncSession) -> None:
    domain = await make_donor(session, "order.example.test")
    first = await _add_address(session, domain, "first@order.example.test")
    second = await _add_address(session, domain, "second@order.example.test")
    third = await _add_address(session, domain, "third@order.example.test")
    verifier = FakeVerifier()
    checker = await _checker(session, verifier, cap=2)

    result = await checker.check([second.id, second.id, first.id, third.id])

    assert verifier.asked == [second.email, first.email]
    assert result[second.id].kind is address_check.Kind.VALID
    assert result[first.id].kind is address_check.Kind.VALID
    assert result[third.id] == address_check.Checked(
        address_check.Kind.HELD, address_check.reached(2)
    )
    assert await _verification_spend(session) == [(1, USAGE_FACT), (1, USAGE_FACT)]


async def test_lost_verdict_and_retry_charge_each_actual_call(session: AsyncSession) -> None:
    domain = await make_donor(session, "retry.example.test")
    contact = await _add_address(session, domain, "editor@retry.example.test")
    verifier = FakeVerifier({contact.email: ProviderLostError("ответ потерян")})
    checker = await _checker(session, verifier, cap=10)

    first = await checker.check([contact.id, contact.id])
    assert first[contact.id].kind is address_check.Kind.HELD
    assert contact.verified_at is None
    assert verifier.asked == [contact.email]
    assert await _verification_spend(session) == [(1, USAGE_ESTIMATED)]

    verifier.answers.clear()
    retry = address_check.Checker(session, verifier, stage=Stage.DONORS)
    second = await retry.check([contact.id, contact.id])
    assert second[contact.id].kind is address_check.Kind.VALID
    assert verifier.asked == [contact.email, contact.email]
    assert await _verification_spend(session) == [(1, USAGE_ESTIMATED), (1, USAGE_FACT)]

    cached = await retry.check([contact.id])
    assert cached[contact.id].kind is address_check.Kind.TRUSTED
    assert len(verifier.asked) == 2
    assert await _verification_spend(session) == [(1, USAGE_ESTIMATED), (1, USAGE_FACT)]
