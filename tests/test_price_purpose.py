"""№2355. Проверяем выбор цены через настоящий путь записи ответа на тестовой БД."""

from __future__ import annotations

from decimal import Decimal
from unittest.mock import AsyncMock, patch

import pytest
from backend.features.core.domain import ReplyKind
from backend.features.core.models.outreach import ReplyModel
from backend.features.replies.attachments import ReplyFiles
from backend.features.replies.extract import MAX_ATTACHED_CHARS, ExtractClient, Extracted, temper
from backend.features.replies.inbound import AttachedText
from backend.features.replies.offers import Offer
from backend.features.replies.outcome import waiting_for_review
from backend.features.replies.pipeline import Parsed, Parser
from backend.features.replies.repository import ReplyRepository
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
        (f"https://{details.DONOR}/p/100/ 150 USD\nother.example $100", "100", (), "сайта"),
        (f"http://{details.DONOR}/100/ $150\nother.example $100", "100", (), "сайта"),
        (f"www.{details.DONOR}/p/100/ $150\nother.example $100", "100", (), "сайта"),
        (f"{details.DONOR}/p/100/ $150\nother.example $100", "100", (), "сайта"),
        (f"https://{details.DONOR}/?id=100 $150\nother.example $100", "100", (), "сайта"),
        (f"https://{details.DONOR}/#100 $150\nother.example $100", "100", (), "сайта"),
        (f"https://{details.DONOR}:100/ $150\nother.example $100", "100", (), "сайта"),
        (f"https://{details.DONOR}:100 $150\nother.example $100", "100", (), "сайта"),
        (f"{details.DONOR}:100/path $150\nother.example $100", "100", (), "сайта"),
        (f"{details.DONOR}:100?id=2 — $150\nother.example $100", "100", (), "сайта"),
        (f"{details.DONOR}:100#page $150\nother.example $100", "100", (), "сайта"),
        (f"{details.DONOR}:150 USD\nother.example:100 USD", "100", (), "сайта"),
        (f"{details.DONOR}:100 €", "100", (), "валюта"),
        (f"https://{details.DONOR}/p/100/", "100", (), "сайта"),
        (f"https://{details.DONOR}/p/100/\n150\nother.example\n100", "100", (), "сайта"),
        (f"https://other.example/{details.DONOR}/100/ $100", "100", (), "сайта"),
        (f"{details.DONOR}\n150\nother.example\n100", "100", (), "сайта"),
        (f"other.example\n100\n{details.DONOR}\n150", "100", (), "сайта"),
        ("first.example\n150\nsecond.example\n100", "100", (), "сайта"),
        ("other.example\n100", "100", (), "сайта"),
        ("other.example\nСтатья 100", "100", (), "сайта"),
        ("other.example\nGuest post 100", "100", (), "сайта"),
        ("other.example\nСсылка 100", "100", (), "сайта"),
        ("other.example\nLink insertion 100", "100", (), "сайта"),
        (f"{details.DONOR}\nСтатья 150\nother.example\nСтатья 100", "100", (), "сайта"),
        (f"{details.DONOR}\nСтатья на 100 дней\nother.example\n100", "100", (), "сайта"),
        (f"{details.DONOR}\nСтатья 100 слов за 150 USD\nother.example 100 USD", "100", (), "сайта"),
        (f"{details.DONOR} 100 слов, $150\nother.example $100", "100", (), "сайта"),
        (f"{details.DONOR} $150 за 100 знаков\nother.example $100", "100", (), "сайта"),
        (f"{details.DONOR} 100 символов — 150\nother.example 100", "100", (), "сайта"),
        (f"{details.DONOR}\nArticle 100 words, $150\nother.example $100", "100", (), "сайта"),
        (f"{details.DONOR} 100-word post $150\nother.example $100", "100", (), "сайта"),
        (f"{details.DONOR} $150 for 100 characters\nother.example $100", "100", (), "сайта"),
        (f"{details.DONOR}\nСтатья 100 слов\nother.example $100", "100", (), "сайта"),
        (f"{details.DONOR} $150 за 100 слов на 30 дней\nother.example $100", "100", (), "сайта"),
        (f"{details.DONOR}\n\nСтатья 100\nother.example\n150", "100", (), "сайта"),
        (f"{details.DONOR}\nСпасибо\nСтатья 100\nother.example\n150", "100", (), "сайта"),
        (f"{details.DONOR} 150\nСтатья 100\nother.example\n100", "100", (), "сайта"),
        (f"{details.DONOR}\n100 дней\nother.example\n100", "100", (), "сайта"),
        (f"{details.DONOR}\n\n100\nother.example\n150", "100", (), "сайта"),
        (f"{details.DONOR}\nСпасибо\n100\nother.example\n150", "100", (), "сайта"),
        (f"{details.DONOR}\n150\n100\nother.example\n100", "100", (), "сайта"),
        (f"{details.DONOR} 150\n100\nother.example\n100", "100", (), "сайта"),
        (f"{details.DONOR} 150 USD на 100 дней\nother.example $100", "100", (), "сайта"),
        (f"{details.DONOR} $150 for 100 days\nother.example $100", "100", (), "сайта"),
        (f"{details.DONOR} 150 на 100 дней\nother.example 100", "100", (), "сайта"),
        (f"150 {details.DONOR} на 100 дней\n100 other.example", "100", (), "сайта"),
        (f"{details.DONOR} $150 на 100 дн.\nother.example $100", "100", (), "сайта"),
        (f"{details.DONOR} $150 на 100 недель\nother.example $100", "100", (), "сайта"),
        (f"$150 {details.DONOR}\n$100 other.example", "100", (), "сайта"),
        (f"150 {details.DONOR}\n100 other.example", "100", (), "сайта"),
        (f"$150 {details.DONOR} | $100 other.example", "100", (), "сайта"),
        (f"{details.DONOR} $150 | $100 other.example", "100", (), "сайта"),
        (f"{details.DONOR} $150 || $100 other.example", "100", (), "сайта"),
        (f"{details.DONOR} $150 | | $100 other.example", "100", (), "сайта"),
        (f"{details.DONOR} $150 ||| $100 other.example", "100", (), "сайта"),
        (f"{details.DONOR} $150 ;; $100 other.example", "100", (), "сайта"),
        (f"{details.DONOR} $150 ... $100 other.example", "100", (), "сайта"),
        (f"{details.DONOR} $150, статья || $100 other.example", "100", (), "сайта"),
        (f"{details.DONOR} €100 || $100 other.example", "100", (), "валюта"),
        (f"$100 other.example || {details.DONOR} $150", "100", (), "сайта"),
        (f"{details.DONOR} $150, статья | $100 other.example", "100", (), "сайта"),
        (f"{details.DONOR} $150, статья; $100 other.example", "100", (), "сайта"),
        (f"{details.DONOR} $150; статья | $100 other.example", "100", (), "сайта"),
        (f"{details.DONOR} €100, статья | $100 other.example", "100", (), "валюта"),
        (f"other.example $100, статья | $150 {details.DONOR}", "100", (), "сайта"),
        (f"$150 {details.DONOR} | other.example $100", "100", (), "сайта"),
        (f"other.example $100 | $150 {details.DONOR}", "100", (), "сайта"),
        (f"$100 other.example | {details.DONOR} $150", "100", (), "сайта"),
        (f"{details.DONOR} $150; $100 other.example", "100", (), "сайта"),
        (f"{details.DONOR} $150, $100 other.example", "100", (), "сайта"),
        (f"{details.DONOR} €100 | $100 other.example", "100", (), "валюта"),
        (f"{details.DONOR} $150,50 | $100 other.example", "100", (), "сайта"),
        (f"100 € {details.DONOR}\n$100 other.example", "100", (), "валюта"),
        ("$100 other.example", "100", (), "сайта"),
        ("first.example $100\nsecond.example $150", "100", (), "сайта"),
        ("other.example $100", "100", (), "сайта"),
        ("Статья $100, ссылка $50", "50", (ARTICLE, LINK), "ссылки"),
        ("Статья $100, ссылка $50", "50", (ARTICLE,), "ссылки"),
        ("Статья 100, ссылка 50", "50", (ARTICLE,), "ссылки"),
        ("Guest post $100\nLink insertion $50", "50", (ARTICLE,), "ссылки"),
        ("100 USD за статью; 50 USD за ссылку", "50", (ARTICLE,), "ссылки"),
        ("Статья $100, ссылка $50,50", "50.50", (ARTICLE,), "ссылки"),
        ("$100 в месяц или $900 в год", "100", (MONTH, YEAR), "месяц"),
        ("100 в месяц или 900 в год", "100", (), "месяц"),
        ("900 в год или 100 в месяц", "100", (), "месяц"),
        ("100 или 900", "100", (MONTH, YEAR), "месяц"),
        ("Статья 100 €", "100", (), "валюта"),
        ("Article €100", "100", (), "валюта"),
        (f"{details.DONOR} 100 €\nother.example $100", "100", (), "валюта"),
        (f"other.example $100 | {details.DONOR} €100", "100", (), "валюта"),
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
    ("text", "reason"),
    [
        (f"{details.DONOR} $100\nother.example $150", "сайта"),
        (f"{details.DONOR} $100 на 150 дней\nother.example $150", "сайта"),
        (f"{details.DONOR} $100 за 150 слов\nother.example $150", "сайта"),
        (f"{details.DONOR} $100 | $150 other.example", "сайта"),
        (f"{details.DONOR} $100 || $150 other.example", "сайта"),
        (f"https://{details.DONOR}/p/150/ $100\nother.example $150", "сайта"),
        (f"{details.DONOR}\n100\nother.example\n150", "сайта"),
        (f"$100 {details.DONOR}\n$150 other.example", "сайта"),
        (f"{details.DONOR} $150\nother.example $100", "сайта"),
        (f"{details.DONOR} $100, без пометки €150\nother.example $150", "валюта"),
        (f"{details.DONOR} $100\nother.example $200\nбез пометки $150", "сайта"),
        (f"{details.DONOR} $100\nother.example\nбез пометки $150", "сайта"),
        (f"{details.DONOR} $100\nбез пометки €150\nother.example $150", "валюта"),
        (f"{details.DONOR} $100\n\nбез пометки $150", "сайта"),
        (f"{details.DONOR} $100\nСпасибо\nбез пометки $150", "сайта"),
    ],
)
async def test_conflicting_price_pair_waits_for_review(
    session: AsyncSession, text: str, reason: str
) -> None:
    found = Extracted(
        price_white=Decimal("100"),
        price_grey=Decimal("150"),
        currency="USD",
        placement="sells",
        confidence=0.95,
    )
    assert temper(found, text=text).confidence == 0.95
    parsed, reply = await _parse(session, text, found)
    assert not parsed.stored_price
    assert parsed.needs_review
    assert parsed.review_reason is not None
    assert reason in parsed.review_reason
    assert parsed.confidence == reply.confidence == 0.0
    assert waiting_for_review(reply.kind, reply.confidence, reviewed=False)
    assert reply.reviewed_at is None
    assert reply.price_white == Decimal("100")
    assert reply.price_grey == Decimal("150")
    donor = await details._donor(session)
    assert donor.last_price is None
    assert donor.last_price_white is None
    assert donor.last_price_grey is None
    assert donor.last_price_reply_id is None


@pytest.mark.parametrize(
    ("text", "grey"),
    [
        (f"{details.DONOR} $100", None),
        (f"{details.DONOR}:100 USD", None),
        (f"{details.DONOR}:100USD", None),
        (f"{details.DONOR}:100", None),
        (f"{details.DONOR}:100,00 USD", None),
        (f"{details.DONOR}:100 USD\nother.example:150 USD", None),
        (f"www.{details.DONOR}:100 USD", None),
        (f"https://{details.DONOR}:8080 $100", None),
        (f"{details.DONOR}:8080/path $100", None),
        (f"https://{details.DONOR}/p/150/ $100\nother.example $150", None),
        (f"https://{details.DONOR}/p/100/ $100", None),
        (f"100 https://{details.DONOR}/p/150/\n150 other.example", None),
        (f"https://www.{details.DONOR}/?id=150 $100", None),
        (f"https://{details.DONOR}/p/150/\n100\nother.example\n150", None),
        (f"<https://{details.DONOR}/150/> $100", None),
        (f"https://{details.DONOR}/other.example/150/ $100", None),
        ("Статья $100\n-- \nhttps://other.example/p/150/", None),
        (f"{details.DONOR}\n100\nother.example\n150", None),
        (f"other.example\n150\n{details.DONOR}\n100", None),
        (f"{details.DONOR}\n  100  \nother.example\n150", None),
        (f"{details.DONOR}\n100,00\nother.example\n150", None),
        (f"{details.DONOR}\nСтатья 100", None),
        (f"{details.DONOR}\nСтатья 100\nother.example\n150", None),
        (f"{details.DONOR}\nGuest post 100\nother.example\n150", None),
        (f"{details.DONOR}\nСтатья 100,00\nother.example\n150", None),
        (f"other.example\nСтатья 150\n{details.DONOR}\nСтатья 100", None),
        (f"{details.DONOR}\nСтатья 100 на 30 дней\nother.example\n150", None),
        (f"{details.DONOR}\nСтатья 150 слов за 100 USD\nother.example 150 USD", None),
        (f"{details.DONOR}\nСтатья 100 слов за 100 USD\nother.example 150 USD", None),
        (f"{details.DONOR} 150 слов, $100\nother.example $150", None),
        (f"{details.DONOR} 150-word article $100\nother.example $150", None),
        (f"{details.DONOR} $100 за 150 символов на 30 дней\nother.example $150", None),
        (f"100 {details.DONOR} за 150 знаков\n150 other.example", None),
        (f"{details.DONOR} $100 за 100 слов, без пометки $150", Decimal("150")),
        (f"{details.DONOR}\nСтатья 100\nбез пометки 150", Decimal("150")),
        (f"{details.DONOR}\n100\nбез пометки 150", Decimal("150")),
        (f"{details.DONOR}\n100\n-- \nother.example", None),
        (f"{details.DONOR} $100 на 100 дней\nother.example $150", None),
        (f"{details.DONOR} 100 на 30 дней\nother.example 150", None),
        (f"100 {details.DONOR} на 30 дней\n150 other.example", None),
        (f"{details.DONOR} 30 days, price $100\nother.example $150", None),
        (f"$100 {details.DONOR}", None),
        (f"$100 {details.DONOR}\n$150 other.example", None),
        (f"$150 other.example | $100 {details.DONOR}", None),
        (f"{details.DONOR} $100 | $150 other.example", None),
        (f"{details.DONOR} $100 || $150 other.example", None),
        (f"{details.DONOR} $100 | | $150 other.example", None),
        (f"{details.DONOR} $100 ;; $150 other.example", None),
        (f"{details.DONOR} $100 ... $150 other.example", None),
        (f"other.example $150 || $100 {details.DONOR}", None),
        (f"{details.DONOR} $100,00 || $150 other.example", None),
        (f"{details.DONOR} $100 || без пометки $150", Decimal("150")),
        (f"{details.DONOR} $100, без пометки $150 || $200 other.example", Decimal("150")),
        (f"{details.DONOR} $100, статья | $150 other.example", None),
        (f"{details.DONOR} $100, статья; $150 other.example", None),
        (f"{details.DONOR} $100; статья | $150 other.example", None),
        (f"other.example $150, статья | $100 {details.DONOR}", None),
        (f"{details.DONOR} $100, без пометки $150 | $200 other.example", Decimal("150")),
        (f"$100 {details.DONOR} | other.example $150", None),
        (f"other.example $150 | $100 {details.DONOR}", None),
        (f"$150 other.example | {details.DONOR} $100", None),
        (f"{details.DONOR} $100; $150 other.example", None),
        (f"{details.DONOR} $100,00 | $150 other.example", None),
        (f"{details.DONOR} $100 | без пометки $150", Decimal("150")),
        (f"{details.DONOR} $100 other.example $150", None),
        (f"100 {details.DONOR}\n150 other.example", None),
        (f"$100 {details.DONOR}\n-- \nother.example", None),
        ("Статья $100\n-- \nother.example", None),
        ("От $100 до $200", None),
        ("С пометкой $100, без пометки $150", Decimal("150")),
        (f"{details.DONOR} с пометкой $100, без пометки $150", Decimal("150")),
        (f"{details.DONOR} с пометкой $100\nбез пометки $150", Decimal("150")),
        (f"{details.DONOR} с пометкой 100\nбез пометки 150", Decimal("150")),
        (f"{details.DONOR}\nс пометкой $100\nбез пометки $150", Decimal("150")),
        (f"{details.DONOR} $100\nбез пометки $150\nother.example $200", Decimal("150")),
        (f"{details.DONOR} $100\nбез пометки $150\n-- \nother.example", Decimal("150")),
        (f"{details.DONOR} $100\n{details.DONOR} $150\nother.example $200", Decimal("150")),
        (f"{details.DONOR} $100\n-- \nother.example", None),
        (f"{details.DONOR} $100\nother.example $150", None),
        (f"other.example €100\n{details.DONOR} $100", None),
        ("100 в год или 150 в месяц", None),
        ("100", None),
        ("Цена статьи 100 USD", None),
        ("100 в месяц", None),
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


@pytest.mark.parametrize(
    "text",
    ["Цена статьи 100 €", f"{details.DONOR} 100 €\nother.example $100"],
)
async def test_wrong_currency_cannot_replace_existing_price(
    session: AsyncSession,
    text: str,
) -> None:
    thread = await details._thread(session)
    original = await details._answer(session, thread, -1, details.BARE)
    reply = ReplyModel(
        thread_id=thread.id,
        kind=ReplyKind.HUMAN,
        raw_body=text,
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
    assert donor.last_price_currency == "USD"
    assert parsed.review_reason is not None
    assert "валюта" in parsed.review_reason
    assert parsed.confidence == 0.0


async def test_invalid_idna_waits_without_logging_host(
    session: AsyncSession,
    caplog: pytest.LogCaptureFixture,
) -> None:
    host = "я" * 63 + ".example"
    parsed, _ = await _parse(session, f"{host} $120", details.BARE)
    assert parsed.needs_review
    assert not parsed.stored_price
    assert "IDNA" in caplog.text
    assert host not in caplog.text
    assert (await details._donor(session)).last_price is None


@pytest.mark.parametrize("domain_id", [None, -1])
async def test_unresolved_domain_requires_review(
    session: AsyncSession,
    domain_id: int | None,
) -> None:
    with patch.object(ReplyRepository, "domain_of", return_value=domain_id):
        parsed, reply = await _parse(session, f"{details.DONOR} $120", details.BARE)
    assert parsed.needs_review
    assert not parsed.stored_price
    assert parsed.review_reason is not None
    assert "сайта" in parsed.review_reason
    assert reply.confidence == 0.0
    assert (await details._donor(session)).last_price is None


@pytest.mark.parametrize(
    "text",
    [
        "Статья от $50 до $100, ссылка $150",
        "Статья со ссылкой $50, статья без пометки $100",
        f"{details.DONOR} статья $50, статья $100\nother.example ссылка $50",
    ],
)
async def test_incomplete_offers_keep_article_price(
    session: AsyncSession,
    text: str,
) -> None:
    found = Extracted(
        price_white=Decimal("50"),
        currency="USD",
        offers=(ARTICLE,),
        placement="sells",
        confidence=0.95,
    )
    parsed, reply = await _parse(session, text, found)
    assert parsed.stored_price
    assert not parsed.needs_review
    assert parsed.review_reason is None
    assert parsed.confidence == 0.95
    donor = await details._donor(session)
    assert donor.last_price == Decimal("50")
    assert donor.last_price_reply_id == reply.id


@pytest.mark.parametrize("text", ["900 в год", "100 в месяц или 900 в год"])
async def test_yearly_price_still_reaches_donor(session: AsyncSession, text: str) -> None:
    found = Extracted(
        price_white=Decimal("900"), currency="USD", placement="sells", confidence=0.95
    )
    parsed, reply = await _parse(session, text, found)
    assert parsed.stored_price
    assert not parsed.needs_review
    assert parsed.review_reason is None
    assert parsed.confidence == reply.confidence == 0.95
    donor = await details._donor(session)
    assert donor.last_price == Decimal("900")
    assert donor.last_price_reply_id == reply.id


async def test_missing_currency_keeps_existing_review(session: AsyncSession) -> None:
    found = Extracted(price_white=Decimal("100"), confidence=0.95)
    parsed, reply = await _parse(session, "Статья 100", found)
    assert parsed.needs_review
    assert not parsed.stored_price
    assert parsed.confidence == reply.confidence == 0.3
    assert parsed.review_reason is not None
    assert "валюта" in parsed.review_reason
    assert reply.currency is None
    assert (await details._donor(session)).last_price is None


@pytest.mark.parametrize("visible", [True, False])
async def test_attachment_currency_within_shared_limit(
    session: AsyncSession,
    visible: bool,
) -> None:
    first = "а" * (MAX_ATTACHED_CHARS // 2)
    price = "120 €"
    remaining = MAX_ATTACHED_CHARS - len(first)
    padding = " " * (remaining - len(price) if visible else remaining)
    files = (
        AttachedText("first.txt", first),
        AttachedText("second.txt", padding + price),
        AttachedText("third.txt", "120 €"),
    )
    with patch.object(ReplyFiles, "texts", return_value=files):
        parsed, reply = await _parse(session, "Статья 120", details.BARE)
    donor = await details._donor(session)
    if visible:
        assert parsed.needs_review
        assert not parsed.stored_price
        assert parsed.review_reason is not None
        assert "валюта" in parsed.review_reason
        assert donor.last_price is None
    else:
        assert parsed.stored_price
        assert not parsed.needs_review
        assert donor.last_price == Decimal("120")
        assert donor.last_price_reply_id == reply.id
