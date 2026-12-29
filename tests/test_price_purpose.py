"""№2355. Проверяем выбор цены через настоящий путь записи ответа на тестовой БД."""

from __future__ import annotations

from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
from backend.features.core.domain import ReplyKind
from backend.features.core.models.outreach import ReplyModel
from backend.features.replies.extract import ExtractClient, Extracted, temper
from backend.features.replies.offers import Offer
from backend.features.replies.outcome import waiting_for_review
from backend.features.replies.pipeline import Parsed, Parser
from sqlalchemy.ext.asyncio import AsyncSession
from tests import test_donor_price_details as details

ARTICLE = Offer(product="guest post", price=Decimal("100"), currency="USD")
LINK = Offer(product="link insertion", price=Decimal("50"), currency="USD")
MONTH = Offer(product="article", price=Decimal("100"), currency="USD", period="month")
YEAR = Offer(product="article", price=Decimal("900"), currency="USD", period="year")


async def _parse(
    session: AsyncSession,
    text: str,
    found: Extracted,
) -> tuple[Parsed, ReplyModel]:
    thread = await details._thread(session)
    reply = ReplyModel(
        thread_id=thread.id,
        kind=ReplyKind.HUMAN,
        raw_body=text,
        from_email=f"editor@{details.DONOR}",
        inbound_message_id=f"<purpose-{thread.id}@{details.DONOR}>",
        created_at=details.DAY,
    )
    session.add(reply)
    await session.flush()
    model = AsyncMock(spec=ExtractClient)
    model.extract.return_value = temper(found, text=text)
    parsed = await Parser(session, model).parse(reply.id)
    await session.flush()
    await session.refresh(reply)
    model.extract.assert_awaited_once()
    return parsed, reply


@pytest.mark.parametrize(
    ("text", "amount", "offers", "reason"),
    [
        (f"{details.DONOR} $150\nother.example $100", "100", (), "сайта"),
        ("first.example $100\nsecond.example $150", "100", (), "сайта"),
        ("other.example $100", "100", (), "сайта"),
        ("Статья $100, ссылка $50", "50", (ARTICLE, LINK), "ссылки"),
        ("$100 в месяц или $900 в год", "100", (MONTH, YEAR), "месяц"),
        ("100 в месяц или 900 в год", "100", (), "месяц"),
        ("Статья 100 €", "100", (), "валюта"),
        ("Article €100", "100", (), "валюта"),
    ],
)
async def test_conflicting_price_waits_for_review(
    session: AsyncSession,
    text: str,
    amount: str,
    offers: tuple[Offer, ...],
    reason: str,
) -> None:
    found = Extracted(
        price_white=Decimal(amount),
        currency="USD",
        offers=offers,
        placement="sells",
        confidence=0.95,
    )
    # Старая проверка числа и наименьшей цены пропускает этот выбор.
    assert temper(found, text=text).confidence == 0.95
    parsed, reply = await _parse(session, text, found)
    assert not parsed.stored_price
    assert parsed.needs_review
    assert parsed.review_reason is not None
    assert reason in parsed.review_reason
    assert parsed.confidence == reply.confidence == 0.0
    assert waiting_for_review(reply.kind, reply.confidence, reviewed=False)
    assert reply.reviewed_at is None
    assert reply.price_white == Decimal(amount)
    assert reply.offers == [offer.as_json() for offer in offers]
    assert reply.model_parse is not None
    donor = await details._donor(session)
    assert donor.last_price is None
    assert donor.last_price_reply_id is None


@pytest.mark.parametrize(
    ("text", "grey"),
    [
        (f"{details.DONOR} $100", None),
        ("От $100 до $200", None),
        ("С пометкой $100, без пометки $150", Decimal("150")),
        (f"{details.DONOR} $100\n-- \nother.example", None),
        (f"{details.DONOR} $100\nother.example $150", None),
        ("Article $100. Link insertion $150.", None),
        ("Статья $100\n> Вопрос о цене 100 €", None),
    ],
)
async def test_supported_price_still_reaches_donor(
    session: AsyncSession, text: str, grey: Decimal | None
) -> None:
    found = Extracted(
        price_white=Decimal("100"),
        price_grey=grey,
        currency="USD",
        placement="sells",
        confidence=0.95,
    )
    parsed, reply = await _parse(session, text, found)
    assert parsed.stored_price
    assert not parsed.needs_review
    assert parsed.review_reason is None
    assert parsed.confidence == 0.95
    donor = await details._donor(session)
    assert donor.last_price == Decimal("100")
    assert donor.last_price_currency == "USD"
    assert donor.last_price_grey == grey
    assert donor.last_price_reply_id == reply.id


async def test_wrong_currency_cannot_replace_existing_price(session: AsyncSession) -> None:
    thread = await details._thread(session)
    original = await details._answer(session, thread, -1, details.BARE)
    reply = ReplyModel(
        thread_id=thread.id,
        kind=ReplyKind.HUMAN,
        raw_body="Цена статьи 100 €",
        from_email=f"editor@{details.DONOR}",
        inbound_message_id=f"<currency-{thread.id}@{details.DONOR}>",
        created_at=details.DAY,
    )
    session.add(reply)
    await session.flush()
    model = AsyncMock(spec=ExtractClient)
    model.extract.return_value = Extracted(
        price_white=Decimal("100"), currency="USD", confidence=0.95
    )
    parsed = await Parser(session, model).parse(reply.id)
    await session.flush()
    assert parsed.needs_review
    assert not parsed.stored_price
    donor = await details._donor(session)
    assert donor.last_price == Decimal("120")
    assert donor.last_price_reply_id == original.id
