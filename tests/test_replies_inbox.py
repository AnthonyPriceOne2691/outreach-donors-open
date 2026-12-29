"""Приём ответов на настоящей базе: привязка, повторы, последствия.

На заглушках эти правила не проверить: все они про то, что после письма
изменилось в базе, а не про то, что вернула функция. Повтор вебхука,
стоп-лист, отметка мёртвого адреса и цена, не попавшая в карточку
донора, — четыре разных таблицы.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from backend.config import outreach as outreach_cfg
from backend.features.core.domain import (
    ContactSource,
    DonorStatus,
    MessageStatus,
    ReplyKind,
    Stage,
    SuppressionReason,
    ThreadStatus,
)
from backend.features.core.models.attachment import ReplyAttachmentModel
from backend.features.core.models.domain import DomainModel
from backend.features.core.models.donor import ContactModel, DonorModel
from backend.features.core.models.ops import SuppressionModel
from backend.features.core.models.outreach import (
    CampaignModel,
    MessageModel,
    ReplyModel,
    ThreadModel,
)
from backend.features.letters import reply_to
from backend.features.outreach.threads import ThreadState, review_of, summarize
from backend.features.replies import outcome, phrases
from backend.features.replies.extract import Extracted
from backend.features.replies.inbound import Attachment, Incoming
from backend.features.replies.offers import Offer
from backend.features.replies.pipeline import Inbox, Parser
from backend.features.replies.repository import ReplyRepository
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from tests import test_reply_service_or_human as pairs
from tests import test_reply_ticket_receipt as tickets
from tests.conftest import billed

NOW = datetime(2026, 9, 21, 12, 0, tzinfo=UTC)
SECRET = "s" * 32
HOST = "donor.example.test"
WROTE_TO = "editor@donor.example.test"


class FakeExtractor:
    """Модель разбора. Возвращает то, что велели, и считает вызовы."""

    def __init__(self, found: Extracted | None = None) -> None:
        self.found = found or Extracted()
        self.calls = 0

    async def extract(self, incoming: Incoming) -> Extracted:
        self.calls += 1
        if self.found.tokens_spent:  # счёт вызова — как у настоящего (`shared/llm.post_chat`)
            await billed("reply_parse", self.found.tokens_spent)
        return self.found


@pytest.fixture(autouse=True)
def inbound_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(outreach_cfg, "INBOUND_SECRET", SECRET)


@pytest.fixture
async def sent(session: AsyncSession) -> MessageModel:
    """Наше письмо, которое уже ушло донору."""
    domain = DomainModel(host=HOST)
    campaign = CampaignModel(stage=Stage.DONORS, name="Проверка", status="running")
    session.add_all([domain, campaign])
    await session.flush()

    session.add(DonorModel(domain_id=domain.id, status=DonorStatus.SUITABLE, dr=40))
    contact = ContactModel(domain_id=domain.id, email=WROTE_TO, source=ContactSource.PAGE)
    session.add(contact)
    await session.flush()

    thread = ThreadModel(domain_id=domain.id, campaign_id=campaign.id, contact_id=contact.id)
    session.add(thread)
    await session.flush()

    message = MessageModel(
        campaign_id=campaign.id,
        thread_id=thread.id,
        domain_id=domain.id,
        contact_id=contact.id,
        step=0,
        status=MessageStatus.SENT,
        subject="Advertising rates",
        body="Good afternoon,",
        sent_at=NOW,
        provider_message_id="sg-ours-1",
        internet_message_id="<ours-1@mail.test>",
        idempotency_key=f"donors:{HOST}:0",
    )
    session.add(message)
    await session.commit()
    return message


def reply_from(
    message: MessageModel,
    text: str,
    *,
    sender: str = WROTE_TO,
    message_id: str = "<in-1@site.test>",
    labelled: bool = True,
    **extra: object,
) -> Incoming:
    to = (
        reply_to.address_for(message.id, sender_email="anna@mail.test", secret=SECRET)
        if labelled
        else "info@ours.test"
    )
    values: dict[str, object] = {
        "message_id": message_id,
        "to": (to,),
        "from_email": sender,
        "subject": "Re: Advertising rates",
        "text": text,
    }
    values.update(extra)
    return Incoming(**values)  # type: ignore[arg-type]


async def _count(session: AsyncSession, model: type) -> int:
    rows = await session.execute(select(func.count()).select_from(model))
    return int(rows.scalar_one())


class TestAccepting:
    async def test_label_binds_the_reply_to_the_thread(
        self, session: AsyncSession, sent: MessageModel
    ) -> None:
        got = await Inbox(session, now=NOW).accept(reply_from(sent, "We charge 250 EUR."))

        assert got.bound
        assert got.kind is ReplyKind.HUMAN
        reply = (await session.execute(select(ReplyModel))).scalars().one()
        assert reply.thread_id == sent.thread_id
        assert reply.raw_body == "We charge 250 EUR."

    async def test_repeat_of_the_webhook_does_not_double_anything(
        self, session: AsyncSession, sent: MessageModel
    ) -> None:
        """Платформа доставляет события «хотя бы один раз» и повторяет их
        при сбое. Без отметки повтор дал бы второй ответ, второй разбор
        и второй платный вызов модели."""
        inbox = Inbox(session, now=NOW)
        await inbox.accept(reply_from(sent, "250 EUR"))
        await session.commit()

        again = await inbox.accept(reply_from(sent, "250 EUR"))

        assert again.duplicate
        assert again.reply_id is None
        assert await _count(session, ReplyModel) == 1

    async def test_unbound_reply_is_kept(self, session: AsyncSession) -> None:
        """Выброшенный ответ выглядит как «донор не ответил», и причину
        будут искать в лестнице контактов."""
        stray = Incoming(
            message_id="<stray@site.test>",
            to=("info@ours.test",),
            from_email="someone@elsewhere.test",
            subject="Hello",
            text="Are you the people who wrote to us?",
        )

        got = await Inbox(session, now=NOW).accept(stray)

        assert not got.bound
        assert got.needs_review
        reply = (await session.execute(select(ReplyModel))).scalars().one()
        assert reply.thread_id is None

    async def test_headers_bind_when_the_label_is_lost(
        self, session: AsyncSession, sent: MessageModel
    ) -> None:
        got = await Inbox(session, now=NOW).accept(
            reply_from(sent, "250 EUR", labelled=False, in_reply_to="<ours-1@mail.test>")
        )

        assert got.bound
        assert got.way.value == "headers"

    async def test_attachments_are_recorded(
        self, session: AsyncSession, sent: MessageModel
    ) -> None:
        """Прайс приходит файлом чаще, чем текстом: ответ, выглядящий
        пустым, — это ответ, из которого не видно главного."""
        await Inbox(session, now=NOW).accept(
            reply_from(
                sent,
                "See attached.",
                attachments=(
                    Attachment(
                        name="price.pdf",
                        size=9,
                        content_type="application/pdf",
                        data=b"%PDF-1.4\n",
                    ),
                ),
            )
        )

        reply = (await session.execute(select(ReplyModel))).scalars().one()
        stored = (
            await session.execute(
                select(ReplyAttachmentModel.name, ReplyAttachmentModel.data).where(
                    ReplyAttachmentModel.reply_id == reply.id
                )
            )
        ).one()
        assert stored.name == "price.pdf"
        assert stored.data == b"%PDF-1.4\n"


class TestConsequencesOnTheBase:
    async def test_unsubscribe_puts_the_address_in_the_stop_list(
        self, session: AsyncSession, sent: MessageModel
    ) -> None:
        """Отписка через ответ — без этапа, как со страницы отписки и по жалобе.

        До 04.10.2026 сюда писался этап кампании, и отписавшийся на этапе
        доноров оставался открыт для писем рекламодателям: все читатели
        стоп-листа берут «пусто или свой этап» (находка сессии «Продаж»).
        """
        await Inbox(session, now=NOW).accept(
            reply_from(sent, "Please unsubscribe me from your list.")
        )

        row = (await session.execute(select(SuppressionModel))).scalars().one()
        assert row.email == WROTE_TO
        assert row.reason is SuppressionReason.UNSUBSCRIBED
        assert row.stage is None

        # Тот же предикат, что у читателей (recipients, sending, exclusions,
        # stoplist): письмо рекламодателю на этот адрес тоже не уйдёт.
        other_stage = or_(
            SuppressionModel.stage.is_(None), SuppressionModel.stage == Stage.ADVERTISERS
        )
        held = await session.scalar(
            select(func.count()).select_from(SuppressionModel).where(other_stage)
        )
        assert held == 1

    async def test_bounce_marks_the_contact_and_the_letter(
        self, session: AsyncSession, sent: MessageModel
    ) -> None:
        await Inbox(session, now=NOW).accept(
            reply_from(sent, "550 5.1.1 user unknown", sender="mailer-daemon@site.test")
        )

        # Сбрасываем в базу, а не перечитываем: `refresh` затёр бы
        # несохранённые изменения значениями из базы.
        await session.flush()
        contact = await session.get(ContactModel, sent.contact_id)
        assert contact is not None
        assert contact.verification_status == "bounced"
        assert sent.status is MessageStatus.BOUNCED

    async def test_answering_address_becomes_preferred(
        self, session: AsyncSession, sent: MessageModel
    ) -> None:
        """Дальше пишем тому, кто отвечает, а не в ящик, где письмо
        пролежало неделю."""
        await Inbox(session, now=NOW).accept(
            reply_from(sent, "We charge 250 EUR.", sender="elena@donor.example.test")
        )

        rows = await session.execute(
            select(ContactModel).where(ContactModel.email == "elena@donor.example.test")
        )
        elena = rows.scalars().one()
        assert elena.last_replied_at == NOW

    async def test_auto_reply_changes_nothing(
        self, session: AsyncSession, sent: MessageModel
    ) -> None:
        await Inbox(session, now=NOW).accept(
            reply_from(sent, "I am out of the office until Monday.")
        )

        assert await _count(session, SuppressionModel) == 0
        await session.flush()
        assert sent.status is MessageStatus.SENT

    async def test_reply_stops_queued_follow_ups(
        self, session: AsyncSession, sent: MessageModel
    ) -> None:
        followup = MessageModel(
            campaign_id=sent.campaign_id,
            thread_id=sent.thread_id,
            domain_id=sent.domain_id,
            contact_id=sent.contact_id,
            step=1,
            status=MessageStatus.QUEUED,
            subject="Re: Advertising rates",
            body="Just checking in",
            idempotency_key=f"donors:{HOST}:1",
        )
        session.add(followup)
        await session.flush()

        await Inbox(session, now=NOW).accept(reply_from(sent, "We charge 250 EUR."))

        await session.flush()
        assert followup.status is MessageStatus.STOPPED


def _service_pair(lang: str, category: str) -> tuple[str, str]:
    """Служебное письмо и похожий ответ человека из набора общего фильтра."""
    question, personal, apology, forwarded, promise = pairs.HUMAN_TEXTS[lang]
    notice = pairs._notice(lang, category)
    human = {
        "receipt": f"{notice}\n{forwarded}",
        "delay": f"{apology}\n{notice}",
        "survey": f"{notice}\n{question}",
        "help": f"{personal}\n{notice}",
        "promise": f"{tickets.NOTICES[lang][1]}\n{promise}",
    }[category]
    return notice, human


async def _saved_inbox_replies(session: AsyncSession, letter: MessageModel) -> list[ReplyModel]:
    await session.flush()
    await session.refresh(letter)
    rows = await session.scalars(
        select(ReplyModel)
        .where(ReplyModel.thread_id == letter.thread_id)
        .order_by(ReplyModel.id)
        .execution_options(populate_existing=True)
    )
    replies = list(rows)
    assert all(reply.message_id == letter.id for reply in replies)
    return replies


@pytest.mark.parametrize("stage", [Stage.DONORS, Stage.ADVERTISERS, Stage.SALES])
@pytest.mark.parametrize("lang", phrases.LANGUAGES)
@pytest.mark.parametrize("category", ["receipt", "delay", "survey", "help", "promise"])
async def test_service_notice_and_human_reply_after_acceptance(
    session: AsyncSession, stage: Stage, lang: str, category: str
) -> None:
    """Только живой ответ переводит диалог к менеджеру и отменяет добивки."""
    letter = await tickets._unanswered_letter(session, stage)
    thread = await session.get(ThreadModel, letter.thread_id)
    assert thread is not None
    assert thread.status is ThreadStatus.OPEN
    due = letter.next_action_at
    assert due is not None
    followup = MessageModel(
        campaign_id=letter.campaign_id,
        thread_id=letter.thread_id,
        domain_id=letter.domain_id,
        contact_id=letter.contact_id,
        sender_id=letter.sender_id,
        step=1,
        status=MessageStatus.QUEUED,
        subject="Re: Publication terms",
        body="Checking in about publication terms.",
        next_action_at=due,
        idempotency_key=f"{stage.value}:notice-followup:{letter.id}",
    )
    session.add(followup)
    await session.flush()

    notice, human = _service_pair(lang, category)
    sender = f"support@{stage.value}.notice.example.test"
    inbox = Inbox(session, now=tickets.NOW)
    first = await inbox.accept(
        reply_from(letter, notice, sender=sender, message_id="<notice@support.example>")
    )
    assert first.bound
    assert not first.duplicate
    assert first.reply_id is not None
    assert first.kind is ReplyKind.AUTO_REPLY
    assert first.rule == pairs.RULES[category]
    assert not first.needs_review
    assert first.review_reason is None
    assert first.to_parse is None
    assert first.to_sales == (first.reply_id if stage is Stage.SALES else None)

    replies = await _saved_inbox_replies(session, letter)
    assert [reply.id for reply in replies] == [first.reply_id]
    saved = replies[0]
    assert saved.raw_body == notice
    assert saved.kind is ReplyKind.AUTO_REPLY
    assert saved.kind_reason == pairs.RULES[category]
    assert await ReplyRepository(session).stage_of(saved) is stage
    assert not review_of(saved, stage).waiting
    assert summarize([letter], replies, stage).state is ThreadState.WAITING
    await session.refresh(thread)
    await session.refresh(followup)
    assert thread.status is ThreadStatus.OPEN
    assert letter.next_action_at == due
    assert followup.status is MessageStatus.QUEUED
    assert followup.next_action_at == due

    second = await inbox.accept(
        reply_from(letter, human, sender=sender, message_id="<human@support.example>")
    )
    assert second.bound
    assert not second.duplicate
    assert second.reply_id is not None
    assert second.reply_id != first.reply_id
    assert second.kind is ReplyKind.HUMAN
    assert second.needs_review
    expected_reason = {
        Stage.DONORS: "цена в ответе не распознана",
        Stage.ADVERTISERS: outcome.ADVERTISER_LEAD,
        Stage.SALES: outcome.SALES_WAITING,
    }[stage]
    assert second.review_reason == expected_reason
    assert second.to_parse == (second.reply_id if stage is Stage.DONORS else None)
    assert second.to_sales == (second.reply_id if stage is Stage.SALES else None)

    replies = await _saved_inbox_replies(session, letter)
    assert [reply.id for reply in replies] == [first.reply_id, second.reply_id]
    previous, answer = replies
    assert previous.kind is ReplyKind.AUTO_REPLY
    assert previous.kind_reason == pairs.RULES[category]
    assert not review_of(previous, stage).waiting
    assert answer.raw_body == human
    assert answer.kind is ReplyKind.HUMAN
    assert answer.kind_reason is None
    assert answer.reviewed_at is None
    summary = summarize([letter], replies, stage)
    assert summary.answered
    assert summary.state is tickets.PENDING_STATES[stage]
    # У рекламодателя менеджер принимает решение по лиду без разбора цены.
    if stage is Stage.ADVERTISERS:
        assert summary.state is ThreadState.LEAD
        assert not review_of(answer, stage).waiting
    else:
        assert review_of(answer, stage).waiting
    await session.refresh(thread)
    await session.refresh(followup)
    assert thread.status is ThreadStatus.REPLIED
    assert letter.next_action_at is None
    assert followup.status is MessageStatus.STOPPED
    assert followup.next_action_at is None


@pytest.mark.parametrize("stage", [Stage.DONORS, Stage.ADVERTISERS, Stage.SALES])
@pytest.mark.parametrize(
    ("subject", "notice", "human", "rule"),
    [
        pytest.param(
            "Re: [#87341]",
            "We have received your request.",
            "We have received your request. Which format do you need?",
            tickets.RULE,
            id="receipt-question",
        ),
        pytest.param(
            "Re: Publication terms",
            "Ваше обращение получено. Номер заявки 87342.",
            "Ваше обращение получено.\nЗаказ № 87342",
            tickets.RULE,
            id="order-signature",
        ),
        pytest.param(
            "Re: Publication terms",
            "We have received your request. We will reply within 48 hours.",
            "We have received your request. We forwarded the draft to our colleague. "
            "We will reply within 48 hours.",
            "служба обещает ответить",
            id="handoff-and-deadline",
        ),
        pytest.param(
            "Re: Publication terms",
            "Rate your conversation",
            "The revised draft is ready for publication.\nRate your conversation",
            "оценка разговора",
            id="embedded-chat-rating",
        ),
        pytest.param(
            "Re: [#87345]",
            "Ваше обращение получено. Ответим в течение 48 часов.",
            "Пришлите макет для согласования.\n\n> Ваше обращение получено.\n"
            "> Ответим в течение 48 часов.",
            tickets.RULE,
            id="quoted-receipt",
        ),
    ],
)
async def test_live_reply_reaches_manager_and_stops_followups(
    session: AsyncSession, stage: Stage, subject: str, notice: str, human: str, rule: str
) -> None:
    """Сначала принимаем уведомление, затем живой ответ в той же переписке."""
    letter = await tickets._unanswered_letter(session, stage)
    thread = await session.get(ThreadModel, letter.thread_id)
    assert thread is not None
    assert thread.status is ThreadStatus.OPEN
    due = letter.next_action_at
    assert due is not None
    followup = MessageModel(
        campaign_id=letter.campaign_id,
        thread_id=letter.thread_id,
        domain_id=letter.domain_id,
        contact_id=letter.contact_id,
        sender_id=letter.sender_id,
        step=1,
        status=MessageStatus.QUEUED,
        subject="Re: Publication terms",
        body="Checking the publication date.",
        next_action_at=due,
        idempotency_key=f"{stage.value}:live-followup:{letter.id}",
    )
    session.add(followup)
    await session.flush()
    sender = f"support@{stage.value}.notice.example.test"
    inbox = Inbox(session, now=tickets.NOW)
    first = await inbox.accept(
        reply_from(
            letter,
            notice,
            sender=sender,
            subject=subject,
            message_id="<service-control@support.example>",
        )
    )
    assert first.bound
    assert not first.duplicate
    assert first.reply_id is not None
    assert first.kind is ReplyKind.AUTO_REPLY
    assert first.rule == rule
    assert not first.needs_review
    assert first.review_reason is None
    assert first.to_parse is None
    assert first.to_sales == (first.reply_id if stage is Stage.SALES else None)

    replies = await _saved_inbox_replies(session, letter)
    assert [row.id for row in replies] == [first.reply_id]
    saved = replies[0]
    assert saved.raw_body == notice
    assert saved.kind is ReplyKind.AUTO_REPLY
    assert saved.kind_reason == rule
    assert await ReplyRepository(session).stage_of(saved) is stage
    assert not review_of(saved, stage).waiting
    initial = summarize([letter], replies, stage)
    assert initial.state is ThreadState.WAITING
    assert not initial.answered
    assert initial.last_reply_at is None
    await session.refresh(thread)
    await session.refresh(followup)
    assert thread.status is ThreadStatus.OPEN
    assert letter.next_action_at == due
    assert followup.status is MessageStatus.QUEUED
    assert followup.next_action_at == due

    second = await inbox.accept(
        reply_from(
            letter,
            human,
            sender=sender,
            subject=subject,
            message_id="<live-answer@support.example>",
        )
    )
    assert second.bound
    assert not second.duplicate
    assert second.reply_id is not None
    assert second.reply_id != first.reply_id
    assert second.kind is ReplyKind.HUMAN
    assert second.needs_review
    expected_reason = {
        Stage.DONORS: "цена в ответе не распознана",
        Stage.ADVERTISERS: outcome.ADVERTISER_LEAD,
        Stage.SALES: outcome.SALES_WAITING,
    }[stage]
    assert second.review_reason == expected_reason
    assert second.to_parse == (second.reply_id if stage is Stage.DONORS else None)
    assert second.to_sales == (second.reply_id if stage is Stage.SALES else None)

    replies = await _saved_inbox_replies(session, letter)
    assert [row.id for row in replies] == [first.reply_id, second.reply_id]
    previous, answer = replies
    assert previous.kind is ReplyKind.AUTO_REPLY
    assert previous.kind_reason == rule
    assert not review_of(previous, stage).waiting
    assert answer.raw_body == human
    assert answer.kind is ReplyKind.HUMAN
    assert answer.kind_reason is None
    assert answer.reviewed_at is None
    assert await ReplyRepository(session).stage_of(answer) is stage
    summary = summarize([letter], replies, stage)
    assert summary.answered
    assert summary.last_reply_at == answer.created_at
    assert summary.state is tickets.PENDING_STATES[stage]
    if stage is Stage.ADVERTISERS:
        assert summary.state is ThreadState.LEAD
        assert not review_of(answer, stage).waiting
    else:
        assert review_of(answer, stage).waiting
    await session.refresh(thread)
    await session.refresh(followup)
    assert thread.status is ThreadStatus.REPLIED
    assert letter.next_action_at is None
    assert followup.status is MessageStatus.STOPPED
    assert followup.next_action_at is None


class TestParsingThePrice:
    async def _accept(self, session: AsyncSession, sent: MessageModel, text: str) -> int:
        got = await Inbox(session, now=NOW).accept(reply_from(sent, text))
        await session.flush()
        assert got.reply_id is not None
        return got.reply_id

    async def test_confident_price_reaches_the_donor(
        self, session: AsyncSession, sent: MessageModel
    ) -> None:
        reply_id = await self._accept(session, sent, "Placement is 250 EUR.")
        extractor = FakeExtractor(
            Extracted(price_white=Decimal("250"), currency="EUR", confidence=0.95)
        )

        parsed = await Parser(session, extractor, now=NOW).parse(reply_id)  # type: ignore[arg-type]

        assert parsed.stored_price
        donor = (await session.execute(select(DonorModel))).scalars().one()
        assert donor.last_price == Decimal("250.00")
        assert donor.last_price_currency == "EUR"

    async def test_unsure_price_does_not_reach_the_donor(
        self, session: AsyncSession, sent: MessageModel
    ) -> None:
        """Ниже порога — в ручную очередь, а не в базу."""
        reply_id = await self._accept(session, sent, "Maybe around 250 EUR, I need to check.")
        extractor = FakeExtractor(
            Extracted(price_white=Decimal("250"), currency="EUR", confidence=0.4)
        )

        parsed = await Parser(session, extractor, now=NOW).parse(reply_id)  # type: ignore[arg-type]

        assert not parsed.stored_price
        assert parsed.needs_review
        donor = (await session.execute(select(DonorModel))).scalars().one()
        assert donor.last_price is None
        # Разобранное всё равно сохранено: человек должен видеть, что
        # именно модель предложила, рядом с исходным текстом.
        reply = await session.get(ReplyModel, reply_id)
        assert reply is not None
        assert reply.price_white == Decimal("250.00")

    async def test_currency_is_kept_as_named(
        self, session: AsyncSession, sent: MessageModel
    ) -> None:
        """Конвертации в сервисе нет: подписать евро долларами значит
        записать неверное число."""
        reply_id = await self._accept(session, sent, "Placement is 1200 PLN.")
        extractor = FakeExtractor(
            Extracted(price_white=Decimal("1200"), currency="PLN", confidence=0.9)
        )

        await Parser(session, extractor, now=NOW).parse(reply_id)  # type: ignore[arg-type]

        donor = (await session.execute(select(DonorModel))).scalars().one()
        assert donor.last_price_currency == "PLN"

    async def test_every_named_price_reaches_the_reply_and_the_donor(
        self, session: AsyncSession, sent: MessageModel
    ) -> None:
        """Цены списком (06.10.2026): прочие продукты и ниши раньше уходили
        в заметку, которая не хранится, — теперь лежат у ответа и у донора."""
        reply_id = await self._accept(session, sent, "Guest post 250 EUR, homepage 400 EUR/month.")
        offers = (
            Offer(product="guest post", price=Decimal("250"), currency="EUR"),
            Offer(product="homepage", price=Decimal("400"), currency="EUR", period="month"),
        )
        extractor = FakeExtractor(
            Extracted(price_white=Decimal("250"), currency="EUR", offers=offers, confidence=0.95)
        )

        await Parser(session, extractor, now=NOW).parse(reply_id)  # type: ignore[arg-type]

        listed = [offer.as_json() for offer in offers]
        reply = await session.get(ReplyModel, reply_id)
        assert reply is not None
        assert reply.offers == listed
        assert reply.model_parse is not None
        assert reply.model_parse["offers"] == listed
        donor = (await session.execute(select(DonorModel))).scalars().one()
        assert donor.last_offers == listed

    async def test_unsure_parse_keeps_the_list_at_the_reply_only(
        self, session: AsyncSession, sent: MessageModel
    ) -> None:
        reply_id = await self._accept(session, sent, "Maybe 250 EUR, I need to check.")
        offers = (Offer(product="guest post", price=Decimal("250"), currency="EUR"),)
        extractor = FakeExtractor(
            Extracted(price_white=Decimal("250"), currency="EUR", offers=offers, confidence=0.4)
        )

        await Parser(session, extractor, now=NOW).parse(reply_id)  # type: ignore[arg-type]

        reply = await session.get(ReplyModel, reply_id)
        assert reply is not None
        assert reply.offers == [offers[0].as_json()]
        donor = (await session.execute(select(DonorModel))).scalars().one()
        assert donor.last_offers is None

    async def test_new_price_replaces_the_old_list(
        self, session: AsyncSession, sent: MessageModel
    ) -> None:
        """Список — всегда того же ответа, что цена: прежний рядом с новой
        ценой врал бы. Ответ без прочих цен — пустой список, а не старый."""
        donor = (await session.execute(select(DonorModel))).scalars().one()
        donor.last_offers = [{"product": "old", "price": "1", "niche": None}]
        reply_id = await self._accept(session, sent, "Placement is 250 EUR.")
        extractor = FakeExtractor(
            Extracted(price_white=Decimal("250"), currency="EUR", confidence=0.95)
        )

        await Parser(session, extractor, now=NOW).parse(reply_id)  # type: ignore[arg-type]

        await session.refresh(donor)
        assert donor.last_offers == []
        reply = await session.get(ReplyModel, reply_id)
        assert reply is not None
        assert reply.offers == []

    async def test_model_is_not_called_for_an_auto_reply(
        self, session: AsyncSession, sent: MessageModel
    ) -> None:
        """Разбирать цену в автоответчике — платить за заведомо пустой
        результат."""
        reply_id = await self._accept(session, sent, "I am out of the office until Monday.")
        extractor = FakeExtractor()

        await Parser(session, extractor, now=NOW).parse(reply_id)  # type: ignore[arg-type]

        assert extractor.calls == 0

    async def test_acceptance_itself_never_calls_the_model(
        self, session: AsyncSession, sent: MessageModel
    ) -> None:
        """Платформа повторяет вебхук по таймауту: платный вызов внутри
        запроса означал бы повторные списания."""
        got = await Inbox(session, now=NOW).accept(reply_from(sent, "Placement is 250 EUR."))

        assert got.parse_pending
        reply = await session.get(ReplyModel, got.reply_id or 0)
        assert reply is not None
        assert reply.confidence is None


class TestSellerAnswer:
    """«Не продаём» — ответ на главный вопрос письма, а не пустая цена.

    До 23.09 такой ответ падал в ручную очередь как «цена не распознана»,
    и для отбора он пропадал: сайт сам сказал, что не донор, а отбор об
    этом не узнавал.
    """

    async def _parse(
        self, session: AsyncSession, sent: MessageModel, text: str, found: Extracted
    ) -> Any:
        got = await Inbox(session, now=NOW).accept(reply_from(sent, text))
        await session.flush()
        assert got.reply_id is not None
        parsed = await Parser(session, FakeExtractor(found), now=NOW).parse(got.reply_id)  # type: ignore[arg-type]
        await session.flush()
        return parsed

    async def test_confident_decline_lands_on_the_domain(
        self, session: AsyncSession, sent: MessageModel
    ) -> None:
        text = "Thanks, but we do not accept sponsored posts on our site."
        parsed = await self._parse(
            session, sent, text,
            Extracted(placement="declines", placement_quote="we do not accept sponsored posts",
                      confidence=0.9),
        )  # fmt: skip

        assert not parsed.needs_review, "разбирать человеку тут нечего"
        domain = (await session.execute(select(DomainModel))).scalars().one()
        assert domain.seller_answer == "declines"
        assert domain.seller_answer_reply_id == parsed.reply_id

    async def test_price_means_the_site_sells(
        self, session: AsyncSession, sent: MessageModel
    ) -> None:
        await self._parse(
            session, sent, "Placement is 250 EUR.",
            Extracted(price_white=Decimal("250"), currency="EUR", placement="sells",
                      confidence=0.95),
        )  # fmt: skip

        domain = (await session.execute(select(DomainModel))).scalars().one()
        assert domain.seller_answer == "sells"

    async def test_unsure_decline_waits_for_a_human(
        self, session: AsyncSession, sent: MessageModel
    ) -> None:
        """По «не продаём» домен уходит из отбора на год — догадке этого нельзя."""
        parsed = await self._parse(
            session, sent, "Let me think about it.",
            Extracted(placement="declines", placement_quote="let me think", confidence=0.4),
        )  # fmt: skip

        assert parsed.needs_review
        domain = (await session.execute(select(DomainModel))).scalars().one()
        assert domain.seller_answer is None


class TestUnsubscribeIsForeverOnEveryStage:
    """Отписка ложится строкой без этапа и без срока, даже если у адреса уже есть
    другая строка стоп-листа. До 07.10.2026 `suppress` пропускал запись при ЛЮБОЙ
    строке адреса: ручная строка одного этапа оставляла открытыми остальные, строка
    со сроком открывала адрес, когда срок выходил. Пропуск — только при бессрочной
    строке без этапа: адрес уже закрыт везде и навсегда."""

    @staticmethod
    async def _rows(session: AsyncSession) -> list[tuple[str, str, bool]]:
        """(этап, причина, бессрочна ли) — по строкам адреса, с повторами."""
        found = await session.execute(
            select(
                SuppressionModel.stage, SuppressionModel.reason, SuppressionModel.expires_at
            ).where(SuppressionModel.email == WROTE_TO)
        )
        return sorted(
            (stage.value if stage else "—", reason.value, expires is None)
            for stage, reason, expires in found.all()
        )

    async def test_a_row_of_one_stage_gets_a_row_for_every_stage(
        self, session: AsyncSession
    ) -> None:
        session.add(
            SuppressionModel(email=WROTE_TO, stage=Stage.SALES, reason=SuppressionReason.MANUAL)
        )
        await session.flush()

        await ReplyRepository(session).suppress(WROTE_TO)
        await session.flush()

        assert await self._rows(session) == [("sales", "manual", True), ("—", "unsubscribed", True)]

    @pytest.mark.parametrize("reason", [SuppressionReason.MANUAL, SuppressionReason.SUPPLIER])
    async def test_a_general_row_with_a_term_gets_a_forever_one(
        self, session: AsyncSession, reason: SuppressionReason
    ) -> None:
        session.add(
            SuppressionModel(email=WROTE_TO, reason=reason, expires_at=NOW + timedelta(days=30))
        )
        await session.flush()

        await ReplyRepository(session).suppress(WROTE_TO)
        await session.flush()

        assert await self._rows(session) == sorted(
            [("—", reason.value, False), ("—", "unsubscribed", True)]
        )

    async def test_a_forever_general_row_is_not_doubled(self, session: AsyncSession) -> None:
        session.add(SuppressionModel(email=WROTE_TO, reason=SuppressionReason.UNSUBSCRIBED))
        await session.flush()

        await ReplyRepository(session).suppress(WROTE_TO)
        await session.flush()

        assert await self._rows(session) == [("—", "unsubscribed", True)]


class TestKindReason:
    """Почему ответ — автоответ — ложится к ответу в минуту приёма (`kind_reason`, 27.11.2026):
    заголовков письма в базе нет, и без неё спорный автоответ проверить нечем."""

    async def test_a_machine_signed_reply_keeps_the_header(
        self, session: AsyncSession, sent: MessageModel
    ) -> None:
        incoming = reply_from(
            sent, "Thanks, we will get back to you.", headers={"Precedence": "bulk"}
        )

        got = await Inbox(session, now=NOW).accept(incoming)

        reply = await session.get(ReplyModel, got.reply_id)
        assert reply is not None
        assert reply.kind is ReplyKind.AUTO_REPLY
        assert reply.kind_reason == "автоответчик по заголовкам (Precedence: bulk)"

    async def test_a_reply_by_words_keeps_the_rule(
        self, session: AsyncSession, sent: MessageModel
    ) -> None:
        incoming = reply_from(sent, "I am out of the office until Monday.")

        got = await Inbox(session, now=NOW).accept(incoming)

        reply = await session.get(ReplyModel, got.reply_id)
        assert reply is not None
        assert reply.kind is ReplyKind.AUTO_REPLY
        assert reply.kind_reason == "автоответчик по тексту"

    async def test_a_human_reply_has_no_reason(
        self, session: AsyncSession, sent: MessageModel
    ) -> None:
        got = await Inbox(session, now=NOW).accept(reply_from(sent, "We charge 250 EUR."))

        reply = await session.get(ReplyModel, got.reply_id)
        assert reply is not None
        assert reply.kind is ReplyKind.HUMAN
        assert reply.kind_reason is None

    async def test_an_unbound_auto_reply_keeps_its_reason_too(
        self, session: AsyncSession, sent: MessageModel
    ) -> None:
        incoming = reply_from(
            sent,
            "Thanks, we will get back to you.",
            labelled=False,
            sender="robot@elsewhere.test",
            headers={"Auto-Submitted": "auto-replied (vacation)"},
        )

        got = await Inbox(session, now=NOW).accept(incoming)

        reply = await session.get(ReplyModel, got.reply_id)
        assert reply is not None
        assert not got.bound
        assert reply.kind_reason == "автоответчик по заголовкам (Auto-Submitted: auto-replied)"
