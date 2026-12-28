"""Четыре числовых показателя доменов отправки на синтетических данных."""

from __future__ import annotations

from backend.cli.facts_domains import SELECT
from backend.features.core.domain import Stage
from backend.features.core.models.outreach import SenderModel, SendingDomainModel
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


def _sender(number: int, domain: str, *, enabled: bool = True) -> SenderModel:
    return SenderModel(
        domain=domain,
        email=f"box{number}@mail.example",
        stage=Stage.DONORS,
        daily_cap=10,
        enabled=enabled,
    )


def _domain(domain: str) -> SendingDomainModel:
    return SendingDomainModel(domain=domain, stage=Stage.SALES, daily_limit=10)


async def _counts(session: AsyncSession) -> dict[int, int]:
    await session.flush()
    rows = (await session.execute(text(SELECT))).tuples().all()
    assert len(rows) == 4
    assert [code for code, _ in rows] == [1, 2, 3, 4]
    assert all(type(value) is int for row in rows for value in row)
    return dict(rows)


async def test_empty_sources_have_four_zero_counts(session: AsyncSession) -> None:
    assert await _counts(session) == {1: 0, 2: 0, 3: 0, 4: 0}


async def test_union_normalizes_domains_and_keeps_subdomains(session: AsyncSession) -> None:
    session.add_all(
        [
            _sender(1, "Mail.example"),
            _sender(2, "  MAIL.EXAMPLE  "),
            _sender(3, "mail.example."),
            _sender(4, "sub.mail.example", enabled=False),
            _domain("\tmail.EXAMPLE "),
            _domain("other.example"),
            _domain(" OTHER.EXAMPLE. "),
            _domain("third.example"),
        ]
    )
    assert await _counts(session) == {1: 2, 2: 3, 3: 4, 4: 0}


async def test_missing_domains_count_senders_individually(session: AsyncSession) -> None:
    session.add_all(
        [
            _sender(1, ""),
            _sender(2, ""),
            _sender(3, "  "),
            _sender(4, "\t\n"),
            _sender(5, "valid.example"),
            _domain(""),
            _domain("  "),
        ]
    )
    assert await _counts(session) == {1: 1, 2: 0, 3: 1, 4: 4}


async def test_domain_without_sender_is_in_the_union(session: AsyncSession) -> None:
    session.add(_domain("listed.example"))
    assert await _counts(session) == {1: 0, 2: 1, 3: 1, 4: 0}


async def test_sender_without_domain_record_is_in_the_union(session: AsyncSession) -> None:
    session.add_all([_sender(1, "only.example"), _sender(2, "only.example")])
    assert await _counts(session) == {1: 1, 2: 0, 3: 1, 4: 0}
