"""Даты возвращения в английских автоответах продаж и исключение цитат."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from backend.features.core.models.outreach import ReplyModel
from backend.features.sales import ooo
from backend.features.sales.ooo import Postponed, postpone, return_date
from scripts.complexity import measure_file
from sqlalchemy.ext.asyncio import AsyncSession
from tests.test_sales_reply_routing import sales_letter


def test_ooo_file_complexity() -> None:
    metrics = measure_file(Path(ooo.__file__))
    assert metrics.complexity <= 8, metrics


def test_date_candidates_preserve_order_and_duplicates() -> None:
    text = (
        "14/10 | 2026-10-15 | December 10–18 | 10–18 December | "
        "18–10 December | December 18–10 | Dec 28 to Jan 5 | 16.10.26"
    )
    assert list(ooo._candidates(text)) == [
        (18, 12, None),
        (18, 12, None),
        (5, 1, None),
        (15, 10, 2026),
        (16, 10, 2026),
        (14, 10, None),
    ]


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


@pytest.mark.parametrize(
    ("text", "back"),
    [
        ("Back January 5 at 09.02 UTC", date(2027, 1, 5)),
        ("Back January 5 at 09.02", date(2027, 1, 5)),
        ("Back January 5, 09.02 UTC", date(2027, 1, 5)),
        ("Back January 5, 09.02 GMT", date(2027, 1, 5)),
        ("Back January 5 AT 09.02", date(2027, 1, 5)),
        ("Back at 09.12 January 5", date(2027, 1, 5)),
        ("Back on 09.02", date(2027, 2, 9)),
        ("Back on 09.02.2027 at 10.03 UTC", date(2027, 2, 9)),
    ],
)
async def test_postpone_utc(session: AsyncSession, text: str, back: date) -> None:
    received = datetime(2026, 12, 29, 11, 30, tzinfo=UTC)
    letter = await sales_letter(session)
    assert letter.thread_id is not None
    letter.next_action_at = received + timedelta(days=1)
    await session.flush()
    reply = ReplyModel(thread_id=letter.thread_id, raw_body=text, created_at=received)
    expected = datetime.combine(back, datetime.min.time(), tzinfo=UTC)

    result = await postpone(session, reply, delay_days=7, now=received + timedelta(hours=2))

    await session.flush()
    await session.refresh(letter)
    assert result.back == back
    assert result.until == expected
    assert result.moved == 1
    assert letter.next_action_at == expected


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


@pytest.mark.parametrize(
    ("text", "received", "expected"),
    [
        ("December 10–18", date(2026, 12, 1), date(2026, 12, 18)),
        ("10–18 December", date(2026, 12, 1), date(2026, 12, 18)),
        ("from Dec 28 to Jan 5", date(2026, 12, 20), date(2027, 1, 5)),
        ("from Dec 28 to Jan 5", date(2027, 1, 2), date(2027, 1, 5)),
        ("December 10–18", date(2026, 12, 15), date(2026, 12, 18)),
        ("December 10–18", date(2026, 12, 18), date(2026, 12, 18)),
        ("December 10–18", date(2026, 12, 19), None),
        ("Dec. 10th - 18th, 2026", date(2026, 12, 1), date(2026, 12, 18)),
        ("December 10–18, 2025", date(2026, 12, 1), None),
        ("December 10–32", date(2026, 12, 1), None),
        ("December 18–10", date(2026, 12, 1), None),
        ("18–10 December", date(2026, 12, 1), None),
        ("February 20–29", date(2027, 12, 15), date(2028, 2, 29)),
        ("February 20–29", date(2026, 12, 15), None),
        ("Back December 10", date(2026, 12, 1), date(2026, 12, 10)),
        ("Back December 10–18. Also back Dec 22.", date(2026, 12, 1), date(2026, 12, 22)),
    ],
)
def test_english_return_range_end(text: str, received: date, expected: date | None) -> None:
    assert return_date(text, received) == expected


@pytest.mark.parametrize(
    "text",
    [
        "Back December 10 - 12pm",
        "Back December 10 - 11am",
        "Back December 10 - 12 PM",
        "Back December 10 - 11 AM",
        "Back December 10 - 12 p.m.",
        "Back December 10 - 11 a.m.",
        "Back December 10 - 9am",
        "Back December 10 - 12:30 pm",
        "Back December 10 - 12.30 pm",
        "Back December 10 - 11.30 am",
        "Back December 10 - 11.01 am",  # Время не переносит возвращение на 11 января.
        "Back December 10 - 9.30",
        "Back December 10 - 14.30",
    ],
)
def test_time_after_single_date_is_not_a_range_end(text: str) -> None:
    assert return_date(text, date(2026, 12, 1)) == date(2026, 12, 10)


@pytest.mark.parametrize("separator", ["–", "—", "-", " to "])
def test_range_end_before_colon(separator: str) -> None:
    received = date(2026, 12, 1)
    expected = date(2026, 12, 18)
    days = f"10{separator}18"
    assert return_date(f"Out December {days}: urgent matters", received) == expected
    assert return_date(f"Out {days} December: urgent matters", received) == expected
    assert return_date(f"Back December 10{separator}18:30", received) == date(2026, 12, 10)
    assert return_date("Back at 10:30", received) is None


async def test_range_before_colon_postpones_to_last_day(session: AsyncSession) -> None:
    received = datetime(2026, 12, 1, 11, 30, tzinfo=UTC)
    letter = await sales_letter(session)
    assert letter.thread_id is not None
    letter.next_action_at = received + timedelta(days=1)
    await session.flush()
    reply = ReplyModel(
        thread_id=letter.thread_id,
        raw_body="Out December 10–18: urgent matters only.\n\n> Back December 24",
        created_at=received,
    )

    result = await postpone(session, reply, delay_days=7, now=received)

    await session.flush()
    await session.refresh(letter)
    assert result.back == date(2026, 12, 18)
    assert result.until == datetime(2026, 12, 18, tzinfo=UTC)
    assert result.moved == 1
    assert letter.next_action_at == result.until


def test_range_end_before_sentence_period() -> None:
    received = date(2026, 12, 1)
    assert return_date("Out December 10–18.", received) == date(2026, 12, 18)
    assert return_date("Out December 10–18. Back soon.", received) == date(2026, 12, 18)


def test_ordinal_range_end_before_time() -> None:
    text = "Out December 10th - 18th at 12pm"
    assert return_date(text, date(2026, 12, 1)) == date(2026, 12, 18)


def test_range_end_respects_return_window() -> None:
    end = date(2026, 12, 18)
    assert return_date("December 10–18", end - timedelta(days=120)) == end
    assert return_date("December 10–18", end - timedelta(days=121)) is None


@pytest.mark.parametrize(
    ("text", "back"),
    [
        ("Out December 10–18", date(2026, 12, 18)),
        ("Out 10–18 December", date(2026, 12, 18)),
        ("Out from Dec 28 to Jan 5", date(2027, 1, 5)),
        ("Out December 10–18\n\n> Back January 20", date(2026, 12, 18)),
        ("Back December 12\n\n> Out December 20–28", date(2026, 12, 12)),
        ("Out of office\n\n> Out December 20–28", None),
        ("> Out December 20–28", None),
        ("Back December 12", date(2026, 12, 12)),
    ],
)
async def test_range_postpones_only_from_authored_text(
    session: AsyncSession, text: str, back: date | None
) -> None:
    received = datetime(2026, 12, 1, 11, 30, tzinfo=UTC)
    letter = await sales_letter(session)
    assert letter.thread_id is not None
    letter.next_action_at = received + timedelta(days=1)
    await session.flush()
    reply = ReplyModel(thread_id=letter.thread_id, raw_body=text, created_at=received)
    expected = (
        datetime.combine(back, datetime.min.time(), tzinfo=UTC)
        if back is not None
        else received + timedelta(days=7)
    )

    result = await postpone(session, reply, delay_days=7, now=received + timedelta(hours=2))

    await session.flush()
    await session.refresh(letter)
    assert result.back == back
    assert result.until == expected
    assert result.moved == 1
    assert letter.next_action_at == expected


async def test_range_preserves_later_due_date(session: AsyncSession) -> None:
    received = datetime(2026, 12, 1, 11, 30, tzinfo=UTC)
    later = datetime(2026, 12, 22, 16, 45, tzinfo=UTC)
    letter = await sales_letter(session)
    assert letter.thread_id is not None
    letter.next_action_at = later
    await session.flush()
    reply = ReplyModel(
        thread_id=letter.thread_id,
        raw_body="Out December 10–18",
        created_at=received,
    )

    result = await postpone(session, reply, delay_days=7, now=received)

    await session.flush()
    await session.refresh(letter)
    assert result.back == date(2026, 12, 18)
    assert result.until == datetime(2026, 12, 18, tzinfo=UTC)
    assert result.moved == 0
    assert letter.next_action_at == later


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
