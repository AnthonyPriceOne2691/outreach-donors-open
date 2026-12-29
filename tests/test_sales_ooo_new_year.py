"""Дата возвращения из автоответа на стыке года. Все примеры синтетические."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest
from backend.features.core.models.outreach import ReplyModel
from backend.features.sales.ooo import postpone, return_date
from sqlalchemy.ext.asyncio import AsyncSession
from tests.test_sales_reply_routing import sales_letter

RECEIVED = date(2026, 12, 29)


@pytest.mark.parametrize(
    "text",
    [
        "до 11 января 15:00",
        "до 11 января 18:30",
        "до 11 января 12 pm",
        "Back 11 January 15:00",
        "until January 11, 3 pm",
        "31.12–11.01",
    ],
)
def test_time_does_not_replace_the_return_day(text: str) -> None:
    assert return_date(text, RECEIVED) == date(2027, 1, 11)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("back on January 5", date(2027, 1, 5)),
        ("back on January 5, 2027", date(2027, 1, 5)),
        ("back on January 5, 2026", None),
        ("до 11 января 2026", None),
        ("до 11 января 2027", date(2027, 1, 11)),
        ("31.12.2026–11.01.2027", date(2027, 1, 11)),
    ],
)
def test_new_year_respects_an_explicit_year(text: str, expected: date | None) -> None:
    assert return_date(text, RECEIVED) == expected


def test_past_december_does_not_postpone_until_next_december() -> None:
    assert return_date("back on December 28", date(2027, 1, 3)) is None


@pytest.mark.parametrize(
    ("received", "text", "back"),
    [
        (datetime(2026, 12, 29, 10, tzinfo=UTC), "до 11 января 15:00", date(2027, 1, 11)),
        (datetime(2027, 1, 3, 10, tzinfo=UTC), "back on December 28", None),
    ],
)
async def test_new_year_postpones_to_return_or_default_delay(
    session: AsyncSession, received: datetime, text: str, back: date | None
) -> None:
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
