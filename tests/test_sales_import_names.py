"""Сборка имени и повторная загрузка синтетического списка лидов продаж."""

from __future__ import annotations

import pytest
from backend.features.sales import intake
from backend.features.sales.models import SalesHypothesisModel, SalesLeadModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

EMAIL = "liam@studio.example.test"


def _preview(title: str, given: str, last: str) -> intake.Preview:
    text = f"Email;{title};Last Name\n{EMAIL};{given};{last}\n"
    return intake.preview(intake.read_bytes(text.encode(), "names.csv", delimiter=";"))


@pytest.mark.parametrize(
    ("title", "given", "last", "expected"),
    [
        ("First Name", "Liam", "Li", "Liam Li"),
        ("Name", "Liam", "Li", "Liam Li"),
        ("Full Name", "Liam Li", "Li", "Liam Li"),
        ("Name", "Li Liam", "Li", "Li Liam"),
        ("Full Name", "Ana de la Cruz", "de la Cruz", "Ana de la Cruz"),
        ("Full Name", "Ana de  la Cruz", "de la Cruz", "Ana de  la Cruz"),
        ("First Name", "Ana", "de la Cruz", "Ana de la Cruz"),
        ("First Name", "Liam", "", "Liam"),
        ("First Name", "", "Li", "Li"),
    ],
)
def test_import_name(title: str, given: str, last: str, expected: str) -> None:
    found = _preview(title, given, last)

    assert found.problems == []
    assert [lead.name for lead in found.leads] == [expected]


async def test_import_name_twice_keeps_one_lead(session: AsyncSession) -> None:
    hypothesis = SalesHypothesisModel(name="Проверка импорта имён")
    session.add(hypothesis)
    await session.flush()
    hypothesis_id = hypothesis.id
    first = _preview("First Name", "Liam", "Li")
    assert await intake.load(session, first, hypothesis_id, author_id=None) == 1
    await session.commit()

    query = select(SalesLeadModel.id, SalesLeadModel.name).where(SalesLeadModel.email == EMAIL)
    lead_id, name = (await session.execute(query)).one()
    assert name == "Liam Li"

    repeated = _preview("First Name", "Liam", "Li")
    assert await intake.load(session, repeated, hypothesis_id, author_id=None) == 0
    assert repeated.problems == [intake.Problem(2, "уже есть", EMAIL)]
    assert repeated.leads == []
    assert (await session.execute(query)).one() == (lead_id, "Liam Li")
