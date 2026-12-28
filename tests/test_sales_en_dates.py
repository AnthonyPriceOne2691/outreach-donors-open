"""Даты возвращения в английских автоответах продаж и исключение цитат."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

from backend.features.core.models.outreach import ReplyModel
from backend.features.sales.ooo import Postponed, postpone, return_date
from sqlalchemy.ext.asyncio import AsyncSession
from tests.test_sales_reply_routing import sales_letter


async def _postpone_february_29(session: AsyncSession, received: datetime) -> Postponed:
    letter = await sales_letter(session)
    assert letter.thread_id is not None
    letter.next_action_at = received + timedelta(days=1)
    await session.flush()
    reply = ReplyModel(
        thread_id=letter.thread_id,
        raw_body="Back February 29",
        created_at=received,
    )

    result = await postpone(session, reply, delay_days=7, now=received + timedelta(hours=2))

    await session.flush()
    await session.refresh(letter)
    assert result.moved == 1
    assert letter.next_action_at == result.until
    return result


async def test_back_february_29_moves_to_leap_year(session: AsyncSession) -> None:
    received = datetime(2027, 12, 15, 11, 30, tzinfo=UTC)

    result = await _postpone_february_29(session, received)

    assert result.back == date(2028, 2, 29)
    assert result.until == datetime(2028, 2, 29, tzinfo=UTC)


async def test_back_february_29_uses_delay_in_non_leap_year(session: AsyncSession) -> None:
    received = datetime(2026, 12, 15, 11, 30, tzinfo=UTC)

    result = await _postpone_february_29(session, received)

    assert result.back is None
    assert result.until == received + timedelta(days=7)


async def test_quoted_date_is_ignored(session: AsyncSession) -> None:
    """Более поздняя дата в цитате не сдвигает срок возвращения автора."""
    received = datetime(2026, 10, 6, 11, 30, tzinfo=UTC)
    text = "I am out of the office. Back on October 14.\n\n> Can we meet on October 28?"
    assert return_date(text, received.date()) == date(2026, 10, 28)
    letter = await sales_letter(session)
    assert letter.thread_id is not None
    letter.next_action_at = received + timedelta(days=1)
    await session.flush()
    reply = ReplyModel(thread_id=letter.thread_id, raw_body=text, created_at=received)

    result = await postpone(session, reply, delay_days=7, now=received + timedelta(hours=2))

    await session.flush()
    await session.refresh(letter)
    assert result.back == date(2026, 10, 14)
    assert result.until == datetime(2026, 10, 14, tzinfo=UTC)
    assert result.moved == 1
    assert letter.next_action_at == result.until


def test_explicit_non_leap_year_is_not_replaced() -> None:
    received = date(2027, 12, 15)
    assert return_date("Back February 29, 2027", received) is None
    assert return_date("Back February 29, 2028", received) == date(2028, 2, 29)
    assert return_date("Back February 30", received) is None


def test_february_29_respects_return_window() -> None:
    back = date(2028, 2, 29)
    assert return_date("Back February 29", back - timedelta(days=120)) == back
    assert return_date("Back February 29", back - timedelta(days=121)) is None
    assert return_date("Back February 29", back) == back
    assert return_date("Back February 29", back + timedelta(days=1)) is None
