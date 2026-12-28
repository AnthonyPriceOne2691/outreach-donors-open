"""№58. Полный список доменов рассылки и точное совпадение без обращения к сети."""

from __future__ import annotations

import socket
from datetime import UTC, datetime
from unittest.mock import Mock

import pytest
from backend.features.core.domain import SenderStatus, Stage
from backend.features.core.models.outreach import SenderModel, SendingDomainModel
from backend.features.outreach import domain_set
from sqlalchemy.ext.asyncio import AsyncSession

IDN = "пример.рф"
ACE = "xn--e1afmkfd.xn--p1ai"
NOW = datetime(2026, 12, 27, 12, tzinfo=UTC)


def _sender(number: int, domain: str, *, enabled: bool = True) -> SenderModel:
    return SenderModel(
        domain=domain,
        email=f"box-{number}@fixture.example",
        stage=Stage.ADVERTISERS,
        daily_cap=10,
        enabled=enabled,
        status=SenderStatus.FREE if enabled else SenderStatus.PAUSED,
        paused_at=None if enabled else NOW,
    )


def _domain(name: str, *, paused: bool = False) -> SendingDomainModel:
    return SendingDomainModel(
        domain=name,
        stage=Stage.SALES,
        daily_limit=20,
        paused_at=NOW if paused else None,
    )


async def test_empty_sources(session: AsyncSession) -> None:
    assert await domain_set.collect(session) == []


async def test_senders_without_domain_settings(session: AsyncSession) -> None:
    session.add_all(
        [
            _sender(1, "First.Example"),
            _sender(2, "first.example."),
            _sender(3, "paused.example", enabled=False),
        ]
    )
    await session.flush()
    assert await domain_set.collect(session) == ["first.example", "paused.example"]


async def test_configured_domains_without_senders(session: AsyncSession) -> None:
    session.add_all([_domain("new.example"), _domain("held.example", paused=True)])
    await session.flush()
    assert await domain_set.collect(session) == ["held.example", "new.example"]


async def test_complete_domain_list_without_duplicates_or_dns(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    session.add_all(
        [
            _sender(1, "  MAIL.Example.  "),
            _sender(2, "mail.example"),
            _sender(3, "ПРИМЕР.РФ."),
            _sender(4, "child.mail.example"),
            _sender(5, "only-sender.example", enabled=False),
            _sender(6, "mail.example"),
            _domain("mail.example"),
            _domain(ACE),
            _domain("only-domain.example", paused=True),
            _domain("WWW.mail.example."),
            _domain("deep.child.mail.example"),
        ]
    )
    await session.flush()
    dns = Mock(side_effect=AssertionError("Сбор доменов не должен обращаться к DNS"))
    monkeypatch.setattr(socket, "getaddrinfo", dns)
    expected = [
        "child.mail.example",
        "deep.child.mail.example",
        "mail.example",
        "only-domain.example",
        "only-sender.example",
        "www.mail.example",
        ACE,
    ]
    assert await domain_set.collect(session) == expected
    assert session.in_transaction()
    assert await domain_set.collect(session) == expected
    dns.assert_not_called()


async def test_blank_domains_from_both_sources_are_discarded(session: AsyncSession) -> None:
    session.add_all(
        [
            _sender(1, ""),
            _sender(2, " \t "),
            _sender(3, "valid.example"),
            _domain("."),
            _domain("  "),
            _domain(""),
        ]
    )
    await session.flush()
    assert await domain_set.collect(session) == ["valid.example"]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, ""),
        ("", ""),
        (" \t\n", ""),
        (" . ", ""),
        ("  MAIL.Example. ", "mail.example"),
        ("WWW.Mail.Example", "www.mail.example"),
        (IDN, ACE),
        ("  ПРИМЕР.РФ. ", ACE),
        (ACE.upper(), ACE),
        ("Mail.ПРИМЕР.РФ.", f"mail.{ACE}"),
    ],
)
def test_domain_normalization_is_stable(raw: str | None, expected: str) -> None:
    key = domain_set.normalize(raw)
    assert key == expected
    assert domain_set.normalize(key) == key


@pytest.mark.parametrize(
    ("left", "right"),
    [
        (" Mail.Example. ", "mail.example"),
        (IDN, ACE),
        ("MAIL.ПРИМЕР.РФ.", f"mail.{ACE}"),
    ],
)
def test_exact_match_after_normalization(left: str, right: str) -> None:
    assert domain_set.matches(left, right)
    assert domain_set.matches(right, left)


@pytest.mark.parametrize(
    ("left", "right"),
    [
        (None, None),
        ("", "  "),
        (".", ""),
        ("mail.example", ""),
        ("mail.example", "sub.mail.example"),
        ("mail.example", "www.mail.example"),
        ("mail.example", "othermail.example"),
        ("mail.example", "mail.example.invalid"),
        ("first.example", "second.example"),
        (IDN, f"mail.{ACE}"),
        ("box@mail.example", "mail.example"),
    ],
)
def test_no_partial_or_empty_match(left: str | None, right: str | None) -> None:
    assert not domain_set.matches(left, right)
    assert not domain_set.matches(right, left)
