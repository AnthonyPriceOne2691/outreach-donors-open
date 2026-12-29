"""Изоляция повреждённых строк и повторная загрузка синтетических CSV в PostgreSQL."""

from __future__ import annotations

import asyncio

import pytest
from backend.features.core.domain import AuditAction
from backend.features.core.models.access import AuditLogModel
from backend.features.core.models.domain import DomainModel
from backend.features.sales import intake
from backend.features.sales.models import SalesHypothesisModel, SalesLeadModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from tests.committed_db import committed_sessions


async def _hypothesis(session: AsyncSession, name: str = "Первая") -> int:
    hypothesis = SalesHypothesisModel(name=name)
    session.add(hypothesis)
    await session.flush()
    return hypothesis.id


def _preview(text: str) -> intake.Preview:
    return intake.preview(intake.read_bytes(text.encode(), "batch.csv"))


async def _emails(session: AsyncSession) -> list[str]:
    query = select(SalesLeadModel.email).order_by(SalesLeadModel.id)
    return list(await session.scalars(query))


@pytest.mark.parametrize("column", [1, 2, 3], ids=["name", "company", "website"])
async def test_null_in_one_row_keeps_all_99_neighbors(session: AsyncSession, column: int) -> None:
    hypothesis = await _hypothesis(session)
    rows = ["Email;Name;Company;Website"]
    emails = [f"lead{n}@firm{n}.example.test" for n in range(100)]
    bad = "broken\x00value"
    for n, email in enumerate(emails):
        cells = [email, f"Лид {n}", f"Фирма {n}", f"firm{n}.example.test"]
        if n == 49:
            cells[column] = bad
        rows.append(";".join(cells))
    found = _preview("\n".join(rows))

    assert (found.rows, found.rejected) == (100, 1)
    assert found.problems == [intake.Problem(51, "нулевой символ в ячейке", bad)]
    assert await intake.load(session, found, hypothesis, author_id=None) == 99
    assert await _emails(session) == emails[:49] + emails[50:]
    journal = await session.scalar(
        select(AuditLogModel).where(AuditLogModel.action == AuditAction.SALES_LEADS_IMPORTED)
    )
    assert journal is not None
    assert journal.details == {"источник": "batch.csv", "загружено": 99, "отклонено": 1}


async def test_repeated_file_reports_every_existing_address(session: AsyncSession) -> None:
    hypothesis = await _hypothesis(session)
    text = "Email\none@acme.example.test\ntwo@beta.example.test\n"
    assert await intake.load(session, _preview(text), hypothesis, author_id=None) == 2
    again = _preview(text)
    assert await intake.load(session, again, hypothesis, author_id=None) == 0
    assert again.leads == []
    assert (again.rows, again.rejected) == (2, 2)
    assert again.problems == [
        intake.Problem(2, "уже есть", "one@acme.example.test"),
        intake.Problem(3, "уже есть", "two@beta.example.test"),
    ]
    assert await _emails(session) == ["one@acme.example.test", "two@beta.example.test"]


async def test_site_variants_share_one_domain_but_keep_distinct_people(
    session: AsyncSession,
) -> None:
    hypothesis = await _hypothesis(session)
    text = (
        "Email;Website\n"
        "one@acme.example.test;www.acme.example.test\n"
        "two@acme.example.test;acme.example.test.\n"
        "three@acme.example.test;acme.example.test\n"
        "ONE@ACME.example.test;https://www.acme.example.test./about\n"
    )
    found = _preview(text)
    assert await intake.load(session, found, hypothesis, author_id=None) == 3
    assert found.problems == [intake.Problem(5, "уже есть", "one@acme.example.test")]
    assert await _emails(session) == [
        "one@acme.example.test",
        "two@acme.example.test",
        "three@acme.example.test",
    ]
    ids = list(await session.scalars(select(SalesLeadModel.domain_id)))
    assert len(set(ids)) == 1
    query = select(DomainModel.host).where(DomainModel.id == ids[0])
    assert await session.scalar(query) == "acme.example.test"


async def test_existing_lead_stays_in_the_original_hypothesis(session: AsyncSession) -> None:
    first = await _hypothesis(session)
    second = await _hypothesis(session, "Вторая")
    original = _preview("Email;Name\none@acme.example.test;Первый\n")
    assert await intake.load(session, original, first, author_id=None) == 1
    other = _preview("Email;Name\nONE@acme.example.test;Второй\n")
    assert await intake.load(session, other, second, author_id=None) == 0
    reason = f"уже есть в другой гипотезе №{first}"
    assert other.problems == [intake.Problem(2, reason, "one@acme.example.test")]
    query = select(SalesLeadModel.hypothesis_id, SalesLeadModel.name)
    assert (await session.execute(query)).tuples().one() == (first, "Первый")


async def test_retry_after_partial_import_adds_only_missing_leads() -> None:
    emails = [f"lead{n}@acme.example.test" for n in range(6)]
    async with committed_sessions() as made:
        async with made() as setup:
            hypothesis = await _hypothesis(setup)
            partial = _preview("Email\n" + "\n".join(emails[:3]))
            assert await intake.load(setup, partial, hypothesis, author_id=None) == 3
            await setup.commit()
        async with made() as retry:
            table = intake.read_bytes(("Email\n" + "\n".join(emails)).encode(), "batch.csv")
            found = intake.preview(table, given=intake.defaults("en", "DE"))
            assert await intake.load(retry, found, hypothesis, author_id=None) == 3
            assert [lead.line for lead in found.leads] == [5, 6, 7]
            assert found.problems == [
                intake.Problem(n + 2, "уже есть", email) for n, email in enumerate(emails[:3])
            ]
            assert (found.defaulted_language, found.defaulted_place) == (3, 3)
            await retry.commit()
        async with made() as check:
            assert await _emails(check) == emails


async def test_concurrent_imports_add_the_address_once() -> None:
    async with committed_sessions() as made:
        async with made() as setup:
            hypothesis = await _hypothesis(setup)
            await setup.commit()

        async def submit() -> tuple[int, list[intake.Problem]]:
            async with made() as session:
                found = _preview("Email\none@acme.example.test\n")
                count = await intake.load(session, found, hypothesis, author_id=None)
                await session.commit()
                return count, found.problems

        results = await asyncio.wait_for(asyncio.gather(submit(), submit()), timeout=10)
        duplicate = intake.Problem(2, "уже есть", "one@acme.example.test")
        assert sorted(results, key=lambda result: result[0]) == [(0, [duplicate]), (1, [])]
        async with made() as check:
            assert await _emails(check) == ["one@acme.example.test"]
