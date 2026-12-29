"""Отказ доставки закрывает все записи одного адреса на разных сайтах."""

from __future__ import annotations

from backend.features.contacts.dead import bury_address
from backend.features.contacts.preference import DEAD
from backend.features.core.domain import ContactSource
from backend.features.core.models.donor import ContactModel
from sqlalchemy.ext.asyncio import AsyncSession
from tests.conftest import make_donor


def _contact(domain_id: int, email: str) -> ContactModel:
    return ContactModel(
        domain_id=domain_id,
        email=email,
        source=ContactSource.PAGE,
        verification_status="valid",
        verification_score=90,
    )


async def test_bury_address_matches_both_contacts_and_spares_a_similar_one(
    session: AsyncSession,
) -> None:
    first = await make_donor(session, "first.example.test")
    second = await make_donor(session, "second.example.test")
    plain = _contact(first.id, "editor@shared.example.test")
    padded = _contact(second.id, "  Editor@Shared.Example.Test  ")
    other = _contact(second.id, "editor2@shared.example.test")
    session.add_all([plain, padded, other])
    await session.flush()

    count = await bury_address(session, "  EDITOR@shared.example.test  ")
    await session.flush()
    for contact in (plain, padded, other):
        await session.refresh(contact)

    assert count == 2
    assert (plain.verification_status, plain.verification_score) == (DEAD, 0)
    assert (padded.verification_status, padded.verification_score) == (DEAD, 0)
    assert (other.verification_status, other.verification_score) == ("valid", 90)
    assert padded.email == "  Editor@Shared.Example.Test  "
