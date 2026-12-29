"""Подтверждение заявки системой поддержки — автоответчик, а не ответ человека.

Проверка прода 06–09.11.2026: подтверждения служб поддержки пришли с
обычного `support@`, без заголовков автомата и без слов автоответчика — и
стояли ответом человека: ждали его на экране, а добивки по ним оборвались.
Правило узнаёт их по двум признакам сразу — фразе о приёме обращения и номеру
заявки, — потому что каждый по отдельности пишет и живой человек.

Этап 2 задания №2-У0412-1 проверяет путь от приёма до состояния списка
диалогов и карточки. Каждая переписка начинается без входящих. После
уведомления и ответа человека состояние вычисляется по всем сохранённым
ответам этой переписки, в том числе после повторной доставки каждого письма.
У рекламодателей ожидание определяется состоянием лида. У Продаж постановка
технической задачи сама по себе не означает ожидания человека.
Проверка ограничена синтетическими письмами до дальнейшего разбора моделью.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from backend.config import outreach as outreach_cfg
from backend.features.core.domain import MessageStatus, ReplyKind, Stage, ThreadStatus
from backend.features.core.models.donor import ContactModel
from backend.features.core.models.outreach import (
    CampaignModel,
    MessageModel,
    ReplyModel,
    ThreadModel,
)
from backend.features.letters import reply_to
from backend.features.outreach.threads import ThreadState, review_of, summarize
from backend.features.replies import classify, outcome, phrases, ticket_phrases
from backend.features.replies.inbound import Attachment, Incoming
from backend.features.replies.money import amounts_in
from backend.features.replies.pipeline import Inbox
from backend.features.replies.repository import ReplyRepository
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from tests.conftest import make_donor
from tests.test_sales_stage_mail import LEAD, NOW, sales_world, sender

OUR_SUBJECT = "Re: Guest article on donor.test"
RULE = "подтверждение заявки"
GOLDEN = Path(__file__).parent.parent / "scripts" / "data" / "reply_parse_golden.jsonl"


def reply(text: str, *, subject: str = OUR_SUBJECT, sender: str = "support@donor.test") -> Incoming:
    return Incoming(
        message_id="<reply-1@donor.test>",
        to=("anna+m417.7d3a91c2e5@replies.ours.test",),
        from_email=sender,
        subject=subject,
        text=text,
        headers={},
    )


def verdict(text: str, **extra: str) -> classify.Verdict:
    return classify.classify(reply(text, **extra))


# --- подтверждения узнаются ---------------------------------------------------

#: Три вида подтверждений служб поддержки (тексты и номера выдуманы).
PROD_LIKE = {
    "заявка закрыта, оцените": (
        "#123456789 Заявка закрыта: ${Тема}",
        "\u200b\u200bЗдравствуйте.\n\nСпасибо за письмо, ваше обращение было\n"
        "передано в нужный отдел. Если предложение заинтересует, с вами свяжутся.\n\n"
        "Пожалуйста, оцените качество обслуживания\n1\n"
        "<https://rate.test/ru/rate-us/1234567/7654321/1?token=abc>\n2\n"
        "<https://rate.test/ru/rate-us/1234567/7654321/2?token=abc>",
    ),
    "номер в квадратных скобках": (
        "[#12345] Re: Кто отвечает за продвижение donor.test?",
        "Ваше обращение #12345 в службу поддержки получено. Мы уже занимаемся вашим вопросом, "
        "ответ придёт в ближайшее время.",
    ),
    "case assigned": (
        "Support :: Case Creation Confirmation - Case #12345",
        "Thanks for writing in. Your case has been assigned to an agent who will respond "
        "shortly. Your case number is 12345.",
    ),
}


@pytest.mark.parametrize(("subject", "text"), PROD_LIKE.values(), ids=PROD_LIKE.keys())
def test_support_desk_receipts_from_prod_are_auto_replies(subject: str, text: str) -> None:
    got = verdict(text, subject=subject)

    assert got.kind is ReplyKind.AUTO_REPLY
    assert got.rule == RULE


#: Синтетика на девяти языках: номер в теме, фраза о приёме в тексте.
EACH_LANGUAGE = {
    "en": (
        "[#12345] Re: Guest article",
        "Hello, your request has been received and a ticket was opened.",
    ),
    "de": (
        "Re: Gastartikel [Ticket#2099123100]",
        "Vielen Dank, Ihre Anfrage ist bei uns eingegangen.",
    ),
    "fr": (
        "Re: Article invité - Ticket n° 12345",
        "Bonjour, votre demande a bien été enregistrée.",
    ),
    "es": (
        "[#12345] Re: Artículo de invitado",
        "Hola, su solicitud ha sido recibida y será atendida.",
    ),
    "it": (
        "Re: Articolo ospite (TK-12345)",
        "Gentile cliente, la sua richiesta è stata presa in carico.",
    ),
    "pt": (
        "Re: Artigo convidado - Chamado #12345",
        "Olá, recebemos a sua solicitação e retornaremos.",
    ),
    "nl": ("Re: Gastartikel [#12345]", "Beste, wij hebben uw aanvraag in goede orde ontvangen."),
    "pl": (
        "Re: Artykuł gościnny - zgłoszenie nr 12345",
        "Dzień dobry, Twoje zgłoszenie zostało przyjęte.",
    ),
    "ru": ("Re: Гостевая статья [#12345]", "Здравствуйте! Ваше обращение зарегистрировано."),
}


@pytest.mark.parametrize(("subject", "text"), EACH_LANGUAGE.values(), ids=EACH_LANGUAGE.keys())
def test_receipt_in_each_language(subject: str, text: str) -> None:
    got = verdict(text, subject=subject)

    assert got.kind is ReplyKind.AUTO_REPLY, got.rule
    assert got.rule == RULE


@pytest.mark.parametrize(
    "text",
    [
        "Ваше обращение принято и зарегистрировано под номером 1234.",
        "Your ticket has been created. Ticket number: 12345.",
    ],
)
def test_number_in_the_text_is_enough(text: str) -> None:
    """Номер бывает только в тексте: тема у подтверждения — наша."""
    assert verdict(text).rule == RULE


@pytest.mark.parametrize("stage", list(Stage))
def test_receipt_keeps_the_chain_going(stage: Stage) -> None:
    """Подтверждение не ждёт человека и добивки не обрывает — как любой
    автоответ, на каждом этапе."""
    subject, text = PROD_LIKE["номер в квадратных скобках"]
    got = verdict(text, subject=subject)
    then = outcome.decide(got.kind, stage=stage)

    assert not classify.stops_chain(got.kind)
    assert not then.stop_chain
    assert not then.needs_review


# --- живые ответы остаются живыми ---------------------------------------------


def test_thanks_without_a_number_is_a_human() -> None:
    """«Письмо получили, передал маркетологу» пишет человек: номера заявки нет."""
    assert (
        verdict("Ваше письмо получили, передал маркетологу, он вам напишет.").kind
        is ReplyKind.HUMAN
    )


def test_ticket_number_without_a_receipt_is_a_human() -> None:
    """Контакт-центр отвечает по существу в заявку с номером — это ответ, а не подтверждение."""
    got = verdict(
        "Этот вопрос не в ведении нашего контакт-центра. Вы можете обратиться в отдел рекламы.",
        subject="[Контакт-центр] (CC-12345) Кто отвечает за продвижение donor.test",
    )

    assert got.kind is ReplyKind.HUMAN


def test_a_year_after_a_ticket_word_is_not_a_number() -> None:
    """«In case 2025 plans change» — год, а не номер заявки."""
    got = verdict("Thanks, your message was received. In case 2025 plans change, we will write.")

    assert got.kind is ReplyKind.HUMAN


def test_sum_outweighs_a_receipt() -> None:
    """Живой сотрудник поддержки называет цену в ту же заявку: её разбирает модель."""
    got = verdict(
        "Your request has been received. A sponsored post is 150 USD.",
        subject="Re: [#12345] Guest article",
    )

    assert got.kind is ReplyKind.HUMAN
    assert got.rule == "сумма в тексте важнее фразы"


def test_price_file_outweighs_a_receipt() -> None:
    incoming = replace(
        reply(
            "Ваше обращение получено. Прайс во вложении.", subject="[#12345] Re: Гостевая статья"
        ),
        attachments=(Attachment(name="rates.pdf", size=9000, content_type="application/pdf"),),
    )

    assert classify.classify(incoming).kind is ReplyKind.HUMAN


def test_golden_replies_in_a_ticket_thread_stay_human() -> None:
    """Эталон разбора — живые ответы доноров: номер заявки в теме их не меняет."""
    cases = [json.loads(line) for line in GOLDEN.read_text(encoding="utf-8").splitlines() if line]

    wrong = {
        case["id"]: got.rule
        for case in cases
        if (got := verdict(case["text"], subject="Re: [#12345] Guest article")).kind
        is not ReplyKind.HUMAN
    }

    assert not wrong


@pytest.mark.parametrize(
    "table",
    [
        ticket_phrases.TICKET_RECEIPT,
        ticket_phrases.TICKET_WORD,
        ticket_phrases.SUPPORT_RECEIPT,
        ticket_phrases.SUPPORT_DELAY,
        ticket_phrases.SUPPORT_SURVEY,
    ],
)
def test_every_ticket_dictionary_knows_every_language(table: dict[str, tuple[str, ...]]) -> None:
    """Язык, забытый в словаре, — рынок, где подтверждение заявки снова ждёт человека."""
    assert set(table) == set(phrases.LANGUAGES)
    assert all(table[lang] for lang in phrases.LANGUAGES)


@pytest.mark.parametrize(
    ("text", "sums"),
    [
        ("<https://rate.test/ru/rate-us/1234567/7654321/1?token=abc>", set()),
        ("Оцените: https://rate.test/rate-us/1234567/1", set()),
        ("Статья — 150 USD, прайс: https://donor.test/about-us/2024", {Decimal(150)}),
        ("$90 per post, see www.donor.test/us/77", {Decimal(90)}),
    ],
)
def test_number_inside_a_link_is_not_a_sum(text: str, sums: set[Decimal]) -> None:
    """Проверка прода 09.11.2026: «…/rate-us/<номер>/…» читалось суммой в долларах,
    и подтверждение со ссылками «оцените качество» шло правилом суммы как живой ответ."""
    assert amounts_in(text) == sums


# Самостоятельные уведомления без номера, служебных заголовков и адреса робота.
NOTICE_RULES = (
    "приём обращения службой поддержки",
    "задержка обработки обращения",
    "опрос удовлетворённости поддержкой",
)
NOTICES = {
    "en": (
        "We received your support request.",
        "Processing your support ticket is taking longer than usual.",
        "How satisfied were you with our customer support?",
    ),
    "de": (
        "Wir haben Ihre Support-Anfrage erhalten.",
        "Die Bearbeitung Ihrer Support-Anfrage dauert länger als üblich.",
        "Wie zufrieden sind Sie mit unserem Kundenservice?",
    ),
    "fr": (
        "Nous avons bien reçu votre demande d’assistance.",
        "Le traitement de votre demande d’assistance prend plus de temps que prévu.",
        "Êtes-vous satisfait de notre service client ?",
    ),
    "es": (
        "Hemos recibido su solicitud de soporte.",
        "Estamos tardando más de lo habitual en procesar su solicitud de soporte.",
        "¿Qué tan satisfecho está con nuestro servicio de soporte?",
    ),
    "it": (
        "Abbiamo ricevuto la sua richiesta di assistenza.",
        "La gestione della sua richiesta di assistenza richiede più tempo del previsto.",
        "Quanto è soddisfatto del nostro servizio di assistenza?",
    ),
    "pt": (
        "Recebemos a sua solicitação de suporte.",
        "O processamento da sua solicitação de suporte está demorando mais do que o habitual.",
        "Qual é o seu grau de satisfação com nosso atendimento?",
    ),
    "nl": (
        "Wij hebben uw supportverzoek ontvangen.",
        "De verwerking van uw supportverzoek duurt langer dan gebruikelijk.",
        "Hoe tevreden bent u over onze klantenservice?",
    ),
    "pl": (
        "Otrzymaliśmy Twoje zgłoszenie do działu wsparcia.",
        "Obsługa Twojego zgłoszenia trwa dłużej niż zwykle.",
        "Jak oceniasz jakość naszej obsługi klienta?",
    ),
    "ru": (
        "Служба поддержки получила ваше обращение.",
        "Обработка вашего обращения занимает больше времени, чем обычно.",
        "Насколько вы довольны работой нашей службы поддержки?",
    ),
}


HELP_SURVEYS = {
    "en": "Did our support team help you?",
    "de": "Konnte Ihnen unser Support-Team helfen?",
    "fr": "Notre service client a-t-il pu vous aider ?",
    "es": "¿Pudo nuestro equipo de soporte ayudarle?",
    "it": "Il nostro servizio di assistenza le è stato utile?",
    "pt": "Nossa equipe de suporte conseguiu ajudar você?",
    "nl": "Heeft onze klantenservice u kunnen helpen?",
    "pl": "Czy nasz zespół wsparcia Ci pomógł?",
    "ru": "Помогли ли вам специалисты службы поддержки?",
}

DELAY_PROMISES = {
    "en": "Our support team will respond within 48 hours.",
    "de": "Unser Support-Team wird innerhalb von 48 Stunden antworten.",
    "fr": "Notre service client vous répondra sous 48 heures.",
    "es": "Nuestro equipo de soporte le responderá en las próximas 48 horas.",
    "it": "Il nostro servizio clienti risponderà entro 48 ore.",
    "pt": "Nossa equipe de suporte responderá em até 48 horas.",
    "nl": "Ons supportteam zal binnen 48 uur reageren.",
    "pl": "Nasz zespół wsparcia odpowie w ciągu 48 godzin.",
    "ru": "Наша служба поддержки ответит вам в течение 48 часов.",
}


@pytest.mark.parametrize("lang", phrases.LANGUAGES)
def test_direct_support_help_survey(lang: str) -> None:
    text = HELP_SURVEYS[lang]
    for body in (text, f"{text}\nhttps://survey.example.test/rate/45678"):
        got = verdict(body)
        assert got.kind is ReplyKind.AUTO_REPLY
        assert got.rule == NOTICE_RULES[2]
        assert got.reason == NOTICE_RULES[2]
        assert not classify.stops_chain(got.kind)
        for stage in Stage:
            decision = outcome.decide(got.kind, stage=stage)
            assert not decision.stop_chain
            assert not decision.needs_review


@pytest.mark.parametrize("lang", phrases.LANGUAGES)
def test_direct_help_survey_keeps_human_content(lang: str) -> None:
    text = HELP_SURVEYS[lang]
    answer = HUMAN_ANSWERS[lang][0]
    for body in (
        f"{answer}\n{text}",
        f"{text}\n{answer}",
        f"{text}\n150 USD",
        f"{answer}\n\n> {text}",
    ):
        got = verdict(body)
        assert got.kind is ReplyKind.HUMAN, got.rule
        assert classify.stops_chain(got.kind)
    incoming = replace(
        reply(text),
        attachments=(Attachment(name="rates.pdf", size=9000, content_type="application/pdf"),),
    )
    assert classify.classify(incoming).kind is ReplyKind.HUMAN


@pytest.mark.parametrize("lang", phrases.LANGUAGES)
def test_support_delay_with_timed_promise(lang: str) -> None:
    text = f"{NOTICES[lang][1]}\n{DELAY_PROMISES[lang]}"
    got = verdict(text)
    assert got.kind is ReplyKind.AUTO_REPLY
    assert got.rule == "служба обещает ответить"
    assert not classify.stops_chain(got.kind)
    assert verdict(f"{text}\n150 USD").kind is ReplyKind.HUMAN


@pytest.mark.parametrize(
    "text",
    [
        "Помогли ли вам?",
        "Помогли ли вам наши редакторы?",
        "Помогли ли вам специалисты службы поддержки с публикацией статьи?",
        "Did our editors help you?",
        "Did our support team help you choose a publication date?",
    ],
)
def test_help_question_without_a_standalone_support_survey_is_human(text: str) -> None:
    assert verdict(text).kind is ReplyKind.HUMAN


def test_notice_examples_cover_the_project_matrix() -> None:
    assert set(HELP_SURVEYS) == set(phrases.LANGUAGES)
    assert set(DELAY_PROMISES) == set(phrases.LANGUAGES)
    assert set(NOTICES) == set(phrases.LANGUAGES)
    assert len(phrases.LANGUAGES) == 9
    assert all(len(examples) == len(NOTICE_RULES) for examples in NOTICES.values())


@pytest.mark.parametrize("lang", phrases.LANGUAGES)
@pytest.mark.parametrize("category", range(3), ids=["receipt", "delay", "survey"])
def test_support_notice_through_the_shared_filter(lang: str, category: int) -> None:
    text = NOTICES[lang][category]
    got = verdict(text)
    assert got.kind is ReplyKind.AUTO_REPLY
    assert got.rule == NOTICE_RULES[category]
    assert got.reason == NOTICE_RULES[category]
    assert not classify.stops_chain(got.kind)
    for stage in Stage:
        decision = outcome.decide(got.kind, stage=stage)
        assert not decision.stop_chain
        assert not decision.needs_review


@pytest.mark.parametrize("lang", phrases.LANGUAGES)
@pytest.mark.parametrize("category", range(3), ids=["receipt", "delay", "survey"])
def test_support_notice_does_not_hide_a_human_reply(lang: str, category: int) -> None:
    text = NOTICES[lang][category]
    for answer in (
        f"Please send the publication terms.\n{text}",
        f"{text}\nCan you send a draft for approval?",
        f"{text}\nOur price is 150 USD.",
        f"Please send the publication terms.\n\n> {text}",
    ):
        got = verdict(answer)
        assert got.kind is ReplyKind.HUMAN, got.rule
        assert classify.stops_chain(got.kind)
        for stage in Stage:
            assert outcome.decide(got.kind, stage=stage).stop_chain

    incoming = replace(
        reply(text),
        attachments=(Attachment(name="rates.pdf", size=9000, content_type="application/pdf"),),
    )
    assert classify.classify(incoming).kind is ReplyKind.HUMAN


@pytest.mark.parametrize(
    "text",
    [
        "Support",
        "Ticket",
        "Delay",
        "Survey",
        "Заявка",
        "Задержка",
        "Опрос",
        "We received your request for a guest post.",
        "Our editorial team is taking longer than usual to approve your article.",
        "How satisfied are you with our proposed publication terms?",
        "Я передал ваше обращение в службу поддержки. Пришлите условия размещения.",
        "Обработка статьи задерживается. Предлагаем перенести публикацию.",
        "Wir besprechen Ihre Support-Anfrage und das Angebot am Freitag.",
        "Nous proposons un article sur la satisfaction du service client.",
        "Podemos publicar una encuesta de satisfacción en nuestro sitio.",
        "Possiamo pubblicare un articolo sul servizio di assistenza.",
        "Podemos avaliar a proposta de publicação amanhã.",
        "Wij bespreken uw supportverzoek en de publicatievoorwaarden.",
        "Proszę przesłać warunki publikacji artykułu o obsłudze klienta.",
    ],
)
def test_ticket_terms_in_a_numbered_human_thread(text: str) -> None:
    assert verdict(text, subject="Re: [#54321] Guest article").kind is ReplyKind.HUMAN


def test_notice_wrapping_and_survey_link() -> None:
    assert verdict("WE RECEIVED YOUR\nSUPPORT REQUEST!").rule == NOTICE_RULES[0]
    assert verdict("Обработка вашего обращения\nзадерживается.").rule == NOTICE_RULES[1]
    survey = NOTICES["fr"][2]
    assert verdict(f"{survey}\n<https://survey.example.test/rate/45678>").rule == NOTICE_RULES[2]
    assert verdict(f"{survey}\nhttps://survey.example.test/rate/45678").rule == NOTICE_RULES[2]
    assert verdict(f"{survey}\nOur article is ready for publication.").kind is ReplyKind.HUMAN


@pytest.mark.parametrize("category", range(3), ids=["receipt", "delay", "survey"])
async def test_sales_inbox_keeps_notice_and_then_accepts_a_human(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, category: int
) -> None:
    secret = "s" * 32
    monkeypatch.setattr(outreach_cfg, "INBOUND_SECRET", secret)
    due = NOW + timedelta(days=7)
    world = await sales_world(session, status=MessageStatus.SENT, due=due)
    address = reply_to.address_for(
        world.letter.id, sender_email="sales@mail-sales.example.test", secret=secret
    )
    incoming = Incoming(
        message_id=f"<notice-{category}@{LEAD}>",
        to=(address,),
        from_email=f"support@{LEAD}",
        subject=OUR_SUBJECT,
        text=NOTICES["en"][category],
    )
    inbox = Inbox(session, now=NOW)
    got = await inbox.accept(incoming)
    assert got.bound
    assert got.kind is ReplyKind.AUTO_REPLY
    assert got.rule == NOTICE_RULES[category]
    assert not got.needs_review
    assert got.to_parse is None
    assert got.reply_id is not None
    saved = await session.get(ReplyModel, got.reply_id)
    assert saved is not None
    assert saved.thread_id == world.thread.id
    assert saved.kind is ReplyKind.AUTO_REPLY
    assert saved.kind_reason == NOTICE_RULES[category]
    await session.refresh(world.letter)
    assert world.letter.next_action_at == due

    human = replace(
        incoming,
        message_id=f"<human-{category}@{LEAD}>",
        text=f"{NOTICES['en'][category]}\nPlease send the contract for approval.",
    )
    answered = await inbox.accept(human)
    assert answered.bound
    assert answered.kind is ReplyKind.HUMAN
    assert answered.needs_review
    assert answered.review_reason == outcome.SALES_WAITING
    assert answered.to_parse is None
    assert answered.reply_id is not None
    assert answered.reply_id != got.reply_id
    await session.flush()
    human_saved = await session.get(ReplyModel, answered.reply_id)
    assert human_saved is not None
    assert human_saved.kind is ReplyKind.HUMAN
    assert human_saved.thread_id == world.thread.id
    assert human_saved.message_id == world.letter.id
    await session.refresh(world.letter)
    await session.refresh(world.thread)
    assert world.letter.next_action_at is None
    assert world.thread.status is ThreadStatus.REPLIED
    await session.refresh(saved)
    assert saved.kind is ReplyKind.AUTO_REPLY
    assert saved.kind_reason == NOTICE_RULES[category]


# Ручная очередь каждого этапа определяется своим штатным состоянием.
PENDING_STATES = {
    Stage.DONORS: ThreadState.NEEDS_REVIEW,
    Stage.ADVERTISERS: ThreadState.LEAD,
    Stage.SALES: ThreadState.SALES_PENDING,
}

# Для каждой категории свой пограничный ответ на том же языке.
# Первый получит цитату уведомления, второй короткий, третий неоднозначный.
HUMAN_ANSWERS = {
    "en": ("Please send the publication terms.", "Yes.", "We received your request."),
    "de": ("Bitte senden Sie die Konditionen.", "Ja.", "Wir haben Ihre Anfrage erhalten."),
    "fr": ("Envoyez-nous les conditions de publication.", "Oui.", "Nous avons reçu votre demande."),
    "es": ("Envíeme las condiciones de publicación.", "Sí.", "Hemos recibido su solicitud."),
    "it": ("Inviateci le condizioni di pubblicazione.", "Sì.", "Abbiamo ricevuto la richiesta."),
    "pt": ("Envie as condições de publicação.", "Sim.", "Recebemos a sua solicitação."),
    "nl": ("Stuur de publicatievoorwaarden.", "Ja.", "Wij hebben uw aanvraag ontvangen."),
    "pl": ("Proszę przesłać warunki publikacji.", "Tak.", "Otrzymaliśmy Twoje zgłoszenie."),
    "ru": ("Пришлите условия размещения.", "Да.", "Ваше обращение получено."),
}


async def _unanswered_letter(session: AsyncSession, stage: Stage) -> MessageModel:
    """Создать одну отправленную цепочку без ответа, который мог бы исказить очередь."""
    host = f"{stage.value}.notice.example.test"
    domain = await make_donor(session, host, email=f"editor@{host}")
    contact_id = await session.scalar(
        select(ContactModel.id).where(ContactModel.domain_id == domain.id)
    )
    assert contact_id is not None
    box = await sender(session, f"box@{stage.value}.mail.example.test", stage)
    campaign = CampaignModel(name="Проверка уведомлений", stage=stage, status="draft")
    session.add(campaign)
    await session.flush()
    thread = ThreadModel(domain_id=domain.id, campaign_id=campaign.id, contact_id=contact_id)
    session.add(thread)
    await session.flush()
    letter = MessageModel(
        campaign_id=campaign.id,
        thread_id=thread.id,
        domain_id=domain.id,
        contact_id=contact_id,
        sender_id=box.id,
        step=0,
        status=MessageStatus.SENT,
        subject="Publication terms",
        body="Please share your publication terms.",
        sent_at=NOW - timedelta(days=1),
        internet_message_id=f"<sent-{stage.value}@mail.example.test>",
        next_action_at=NOW + timedelta(days=7),
        idempotency_key=f"{stage.value}:{host}:0",
    )
    session.add(letter)
    await session.flush()
    return letter


async def _check_waiting_queue(
    session: AsyncSession,
    letter: MessageModel,
    stage: Stage,
    notice_id: int,
    category: int,
    human_id: int | None = None,
) -> None:
    """Перечитать всю переписку и сверить список, карточку и срок добивки."""
    await session.flush()
    await session.refresh(letter)
    rows = await session.scalars(
        select(ReplyModel)
        .where(ReplyModel.thread_id == letter.thread_id)
        .order_by(ReplyModel.id)
        .execution_options(populate_existing=True)
    )
    replies = list(rows)
    expected_ids = [notice_id] if human_id is None else [notice_id, human_id]
    assert [row.id for row in replies] == expected_ids
    assert all(row.message_id == letter.id for row in replies)
    notice = replies[0]
    assert notice.kind is ReplyKind.AUTO_REPLY
    assert notice.kind_reason == NOTICE_RULES[category]
    assert not review_of(notice, stage).waiting
    summary = summarize([letter], replies, stage)
    if human_id is None:
        assert summary.state is ThreadState.WAITING
        assert not summary.answered
        assert summary.last_reply_at is None
        assert letter.next_action_at == NOW + timedelta(days=7)
        return

    human = replies[1]
    assert human.kind is ReplyKind.HUMAN
    assert human.kind_reason is None
    assert human.reviewed_at is None
    assert summary.state is PENDING_STATES[stage]
    assert summary.answered
    assert summary.last_reply_at == human.created_at
    assert letter.next_action_at is None
    if stage is Stage.ADVERTISERS:
        # Лид ждёт решения по лиду, карточка разбора цены ему не положена.
        assert not review_of(human, stage).waiting
        assert summary.state is ThreadState.LEAD
    else:
        assert review_of(human, stage).waiting
        if stage is Stage.SALES:
            assert review_of(human, stage).reason == outcome.SALES_WAITING


@pytest.mark.parametrize("stage", [Stage.DONORS, Stage.ADVERTISERS, Stage.SALES])
@pytest.mark.parametrize("lang", phrases.LANGUAGES)
@pytest.mark.parametrize("category", range(3), ids=["receipt", "delay", "survey"])
async def test_ticket_notice_and_repeats_reach_the_right_review_queue(
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    stage: Stage,
    lang: str,
    category: int,
) -> None:
    """Уведомление не создаёт ручной работы. Повтор не скрывает живой ответ."""
    secret = "s" * 32
    monkeypatch.setattr(outreach_cfg, "INBOUND_SECRET", secret)
    letter = await _unanswered_letter(session, stage)
    address = reply_to.address_for(
        letter.id, sender_email=f"box@{stage.value}.mail.example.test", secret=secret
    )
    key = f"{stage.value}-{lang}-{category}"
    notice = Incoming(
        message_id=f"<notice-{key}@notice.example.test>",
        to=(address,),
        from_email=f"support@{stage.value}.notice.example.test",
        subject="Re: Publication terms",
        text=NOTICES[lang][category],
    )
    inbox = Inbox(session, now=NOW)
    first = await inbox.accept(notice)
    assert first.bound
    assert not first.duplicate
    assert first.kind is ReplyKind.AUTO_REPLY
    assert first.rule == NOTICE_RULES[category]
    assert first.reply_id is not None
    notice_id = first.reply_id
    assert not first.needs_review
    assert first.review_reason is None
    assert first.to_parse is None
    assert first.to_sales == (notice_id if stage is Stage.SALES else None)
    stored = await session.get(ReplyModel, notice_id)
    assert stored is not None
    assert await ReplyRepository(session).stage_of(stored) is stage
    await _check_waiting_queue(session, letter, stage, notice_id, category)

    repeated = await inbox.accept(notice)
    assert repeated.duplicate
    assert repeated.reply_id is None
    assert repeated.to_parse is None
    assert repeated.to_sales == first.to_sales
    await _check_waiting_queue(session, letter, stage, notice_id, category)

    answer = HUMAN_ANSWERS[lang][category]
    if category == 0:
        answer = f"{answer}\n\n> {notice.text}"
    human = replace(notice, message_id=f"<human-{key}@notice.example.test>", text=answer)
    accepted = await inbox.accept(human)
    assert accepted.bound
    assert not accepted.duplicate
    assert accepted.kind is ReplyKind.HUMAN
    assert accepted.needs_review
    assert accepted.reply_id is not None
    human_id = accepted.reply_id
    assert human_id != notice_id
    assert accepted.to_parse == (human_id if stage is Stage.DONORS else None)
    assert accepted.to_sales == (human_id if stage is Stage.SALES else None)
    if stage is Stage.ADVERTISERS:
        assert accepted.review_reason == outcome.ADVERTISER_LEAD
    if stage is Stage.SALES:
        assert accepted.review_reason == outcome.SALES_WAITING
    await _check_waiting_queue(session, letter, stage, notice_id, category, human_id)

    again = await inbox.accept(human)
    assert again.duplicate
    assert again.reply_id is None
    assert again.to_parse == accepted.to_parse
    assert again.to_sales == accepted.to_sales
    await _check_waiting_queue(session, letter, stage, notice_id, category, human_id)

    # Запоздавший повтор первого уведомления не снимает ответ с ручной очереди.
    late = await inbox.accept(notice)
    assert late.duplicate
    assert late.reply_id is None
    assert late.to_parse is None
    assert late.to_sales == first.to_sales
    await _check_waiting_queue(session, letter, stage, notice_id, category, human_id)
