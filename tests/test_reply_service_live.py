"""Синтетические ответы людей в переписке со службой поддержки."""

from __future__ import annotations

import pytest
from backend.features.core.domain import ReplyKind, Stage
from backend.features.replies import classify, outcome, phrases
from backend.features.replies.inbound import Incoming
from scripts.complexity import ROOT, measure_file

# Приём, вопрос, собственное дополнение, заказ, передача, срок, оценка, короткий ответ.
EXAMPLES = {
    "en": (
        "We have received your request.",
        "Which format do you need?",
        "The revised draft is ready for publication.",
        "Order #45678",
        "We forwarded the draft to our colleague.",
        "We will reply within 48 hours.",
        "Rate your conversation",
        "Thanks, we will review it.",
    ),
    "de": (
        "Wir haben Ihre Anfrage erhalten.",
        "Welches Format benötigen Sie?",
        "Der neue Entwurf ist zur Veröffentlichung bereit.",
        "Bestellung #45678",
        "Wir haben den Entwurf an eine Kollegin weitergeleitet.",
        "Wir werden innerhalb von 48 Stunden antworten.",
        "Bewerten Sie dieses Gespräch",
        "Danke, wir prüfen das.",
    ),
    "fr": (
        "Nous avons reçu votre demande.",
        "Quel format souhaitez-vous ?",
        "La nouvelle version est prête à publier.",
        "Commande #45678",
        "Nous avons transmis le texte à notre collègue.",
        "Nous vous répondrons sous 48 heures.",
        "Évaluez cette conversation",
        "Merci, nous allons vérifier.",
    ),
    "es": (
        "Hemos recibido su solicitud.",
        "¿Qué formato necesitan?",
        "El nuevo borrador está listo para publicar.",
        "Pedido #45678",
        "Hemos enviado el texto a nuestra compañera.",
        "Responderemos en las próximas 48 horas.",
        "Valora esta conversación",
        "Gracias, lo revisaremos.",
    ),
    "it": (
        "Abbiamo ricevuto la sua richiesta.",
        "Quale formato preferite?",
        "La nuova bozza è pronta per la pubblicazione.",
        "Ordine #45678",
        "Abbiamo inoltrato il testo a un collega.",
        "Risponderemo entro 48 ore.",
        "Valuta questa conversazione",
        "Grazie, controlleremo.",
    ),
    "pt": (
        "Recebemos a sua solicitação.",
        "Qual formato preferem?",
        "A nova versão está pronta para publicação.",
        "Pedido #45678",
        "Enviamos o texto a uma colega.",
        "Responderemos em até 48 horas.",
        "Avalie esta conversa",
        "Obrigado, vamos analisar.",
    ),
    "nl": (
        "Wij hebben uw aanvraag ontvangen.",
        "Welk formaat wilt u?",
        "De nieuwe tekst is klaar voor publicatie.",
        "Bestelling #45678",
        "Wij hebben de tekst naar een collega doorgestuurd.",
        "Wij zullen binnen 48 uur reageren.",
        "Beoordeel dit gesprek",
        "Dank u, we bekijken het.",
    ),
    "pl": (
        "Otrzymaliśmy Twoje zgłoszenie.",
        "Jaki format wybieracie?",
        "Nowa wersja jest gotowa do publikacji.",
        "Zamówienie #45678",
        "Przekazaliśmy tekst koledze i koleżance.",
        "Odpowiemy w ciągu 48 godzin.",
        "Oceń tę rozmowę",
        "Dziękujemy, sprawdzimy.",
    ),
    "ru": (
        "Ваше обращение получено.",
        "Какой формат вам нужен?",
        "Новая версия готова к публикации.",
        "Заказ № 45678",
        "Передали текст коллеге.",
        "Ответим в течение 48 часов.",
        "Оцените этот чат",
        "Спасибо, посмотрим.",
    ),
}


def _letter(subject: str, text: str) -> Incoming:
    return Incoming(
        message_id="<live@support.example>",
        to=("inbox@publisher.example",),
        from_email="support@publisher.example",
        subject=subject,
        text=text,
        headers={},
    )


def _cases(lang: str) -> tuple[tuple[str, str], ...]:
    receipt, question, own, order, colleague, promise, rating, short = EXAMPLES[lang]
    ticket = "Re: [#54321]"
    plain = "Re: Draft"
    return (
        (ticket, f"{receipt} {question}"),
        (ticket, f"{receipt}\n{own}"),
        (plain, f"{receipt}\n{order}"),
        (plain, f"{receipt} {colleague} {promise}"),
        (plain, f"{own}\n{rating}"),
        (ticket, f"{short}\n\n> {receipt}\n> {promise}"),
        (ticket, f"{own}\n{receipt}"),
    )


@pytest.mark.parametrize(
    ("filename", "limit"),
    [("classify.py", 8), ("ticket_phrases.py", 1)],
)
def test_reply_function_complexity(filename: str, limit: int) -> None:
    """Максимумы функций по штатной метрике на основе ad4ca3dcdf96."""
    metrics = measure_file(ROOT / "backend" / "features" / "replies" / filename)
    assert metrics.complexity <= limit, metrics


@pytest.mark.parametrize(
    ("start", "end", "addition"),
    [
        ("Your request", "has been received", "we can publish on Tuesday"),
        ("Ihre Anfrage", "ist bei uns eingegangen", "Dienstag passt uns"),
        ("Votre demande", "a été reçue", "mardi nous convient"),
        ("Su solicitud", "ha sido recibida", "el martes nos viene bien"),
        ("La sua richiesta", "è stata ricevuta", "martedì va bene"),
        ("Sua solicitação", "foi recebida", "terça-feira funciona para nós"),
        ("Uw aanvraag", "is ontvangen", "dinsdag komt ons uit"),
        ("Twoje zgłoszenie", "zostało przyjęte", "wtorek nam odpowiada"),
        ("Ваше обращение", "получено", "публикация во вторник согласована"),
    ],
)
def test_personal_text_inside_receipt(start: str, end: str, addition: str) -> None:
    subject = "Re: [#87324]"
    for middle in ("", " (#87324)", " #87324"):
        service = classify.classify(_letter(subject, f"{start}{middle} {end}."))
        assert service.kind is ReplyKind.AUTO_REPLY, service.rule
        assert service.rule == "подтверждение заявки"
        assert not classify.stops_chain(service.kind)

    for middle in (f"({addition})", f"#87324 ({addition})", f"— {addition} —"):
        human = classify.classify(_letter(subject, f"{start} {middle} {end}."))
        assert human.kind is ReplyKind.HUMAN, human.rule
        assert human.reason is None
        assert classify.stops_chain(human.kind)
        for stage in Stage:
            decision = outcome.decide(human.kind, stage=stage)
            assert decision.stop_chain
            assert decision.needs_review


@pytest.mark.parametrize(
    ("start", "end", "addition"),
    [
        ("Your ticket number", "has been created", "we can publish on Tuesday"),
        ("Your ticket No.", "has been created", "the draft is approved"),
        ("Ihre Anfrage Nummer", "ist eingegangen", "Dienstag passt uns"),
        ("Ihre Anfrage Nr.", "ist eingegangen", "der Entwurf ist genehmigt"),
        ("Su solicitud número", "ha sido recibida", "el martes nos viene bien"),
        ("La sua richiesta numero", "è stata ricevuta", "martedì va bene"),
        ("Twoje zgłoszenie numer", "zostało przyjęte", "wtorek nam odpowiada"),
        ("Ваше обращение номер", "получено", "публикация согласована"),
    ],
)
def test_ticket_number_label_inside_receipt(start: str, end: str, addition: str) -> None:
    subject = "Re: Publication"
    prefix = f"{start} 87325"
    service = classify.classify(_letter(subject, f"{prefix} {end}."))
    assert service.kind is ReplyKind.AUTO_REPLY, service.rule
    assert service.rule == "подтверждение заявки"
    assert not classify.stops_chain(service.kind)

    human = classify.classify(_letter(subject, f"{prefix} ({addition}) {end}."))
    assert human.kind is ReplyKind.HUMAN, human.rule
    assert human.reason is None
    assert classify.stops_chain(human.kind)
    for stage in Stage:
        decision = outcome.decide(human.kind, stage=stage)
        assert decision.stop_chain
        assert decision.needs_review


@pytest.mark.parametrize("subject", ["Re: Publication", "Re: [#87326]"])
@pytest.mark.parametrize(
    ("lang", "promise", "personal"),
    [
        (
            "en",
            "Our support team will respond within 48 hours.",
            "Your request (we can publish on Tuesday) has been received.",
        ),
        (
            "de",
            "Unser Support-Team wird innerhalb von 48 Stunden antworten.",
            "Ihre Anfrage (Dienstag passt uns) ist eingegangen.",
        ),
        (
            "fr",
            "Notre service client vous répondra sous 48 heures.",
            "Votre demande (mardi nous convient) a été reçue.",
        ),
        (
            "es",
            "Nuestro equipo de soporte le responderá en las próximas 48 horas.",
            "Su solicitud (el martes nos viene bien) ha sido recibida.",
        ),
        (
            "it",
            "Il nostro servizio clienti risponderà entro 48 ore.",
            "La sua richiesta (martedì va bene) è stata ricevuta.",
        ),
        (
            "pt",
            "Nossa equipe de suporte responderá em até 48 horas.",
            "Sua solicitação (terça-feira funciona para nós) foi recebida.",
        ),
        (
            "nl",
            "Ons supportteam zal binnen 48 uur reageren.",
            "Uw aanvraag (dinsdag komt ons uit) is ontvangen.",
        ),
        (
            "pl",
            "Nasz zespół wsparcia odpowie w ciągu 48 godzin.",
            "Twoje zgłoszenie (wtorek nam odpowiada) zostało przyjęte.",
        ),
        (
            "ru",
            "Наша служба поддержки ответит вам в течение 48 часов.",
            "Ваше обращение (публикация во вторник согласована) получено.",
        ),
    ],
)
def test_team_promise_keeps_personal_receipt(
    subject: str, lang: str, promise: str, personal: str
) -> None:
    service = classify.classify(_letter(subject, promise))
    assert service.kind is ReplyKind.AUTO_REPLY, service.rule
    assert service.rule == "служба обещает ответить"
    assert not classify.stops_chain(service.kind)

    for detail in (personal, EXAMPLES[lang][2]):
        for text in (f"{detail} {promise}", f"{promise} {detail}", f"{detail}\n{promise}"):
            human = classify.classify(_letter(subject, text))
            assert human.kind is ReplyKind.HUMAN, human.rule
            assert human.reason is None
            assert classify.stops_chain(human.kind)
            for stage in Stage:
                decision = outcome.decide(human.kind, stage=stage)
                assert decision.stop_chain
                assert decision.needs_review


def test_polish_handoff_to_one_colleague() -> None:
    subject = "Re: Publikacja"
    promise = "Nasz zespół wsparcia odpowie w ciągu 48 godzin."
    service = classify.classify(_letter(subject, promise))
    assert service.kind is ReplyKind.AUTO_REPLY, service.rule
    assert service.rule == "служба обещает ответить"
    assert not classify.stops_chain(service.kind)
    handoff = "Przekazaliśmy tekst koledze."
    for text in (f"{handoff} {promise}", f"{promise} {handoff}"):
        human = classify.classify(_letter(subject, text))
        assert human.kind is ReplyKind.HUMAN, human.rule
        assert human.reason is None
        assert classify.stops_chain(human.kind)


def test_live_matrix_covers_every_language() -> None:
    assert set(EXAMPLES) == set(phrases.LANGUAGES)
    cases = [case for lang in phrases.LANGUAGES for case in _cases(lang)]
    assert len(set(cases)) == len(cases) >= 60


@pytest.mark.parametrize("lang", phrases.LANGUAGES)
@pytest.mark.parametrize(
    "index",
    range(7),
    ids=["question", "addition", "order", "handoff", "rating", "quote", "preface"],
)
def test_live_service_reply(lang: str, index: int) -> None:
    subject, text = _cases(lang)[index]
    got = classify.classify(_letter(subject, text))
    assert got.kind is ReplyKind.HUMAN, got.rule
    assert got.reason is None
    assert classify.stops_chain(got.kind)
    for stage in Stage:
        decision = outcome.decide(got.kind, stage=stage)
        assert decision.stop_chain
        assert decision.needs_review


@pytest.mark.parametrize("lang", phrases.LANGUAGES)
def test_standalone_receipt_and_rating_are_still_automatic(lang: str) -> None:
    receipt, _, _, _, _, _, rating, _ = EXAMPLES[lang]
    for subject, text, rule in (
        ("Re: [#54321]", receipt, "подтверждение заявки"),
        ("Re: Draft", rating, "оценка разговора"),
    ):
        got = classify.classify(_letter(subject, text))
        assert got.kind is ReplyKind.AUTO_REPLY
        assert got.rule == rule
        assert not classify.stops_chain(got.kind)


@pytest.mark.parametrize(
    "text",
    [
        (
            "Здравствуйте. Спасибо за письмо, ваше обращение было передано в нужный отдел.\n\n"
            "Пожалуйста, оцените качество обслуживания\n"
            "1\n<https://survey.example/rate/1?choice=1>\n"
            "2\n<https://survey.example/rate/2?choice=2>"
        ),
        (
            "Dear Member, Thanks for contacting Example Support. "
            "We have received your message and will get back to you as soon as possible. "
            "Your ticket ID is 76543-A."
        ),
    ],
)
def test_numbered_receipt_preserves_service_format(text: str) -> None:
    got = classify.classify(_letter("Re: [#76543]", text))
    assert got.kind is ReplyKind.AUTO_REPLY
    assert got.rule == "подтверждение заявки"
    assert not classify.stops_chain(got.kind)


@pytest.mark.parametrize("lang", phrases.LANGUAGES)
def test_inline_editorial_addition_stays_human(lang: str) -> None:
    receipt, _, own, _, _, _, _, _ = EXAMPLES[lang]
    text = f"{receipt.rstrip('.')}, {own}"
    got = classify.classify(_letter("Re: [#76543]", text))
    assert got.kind is ReplyKind.HUMAN, got.rule
    assert got.reason is None
    assert classify.stops_chain(got.kind)


@pytest.mark.parametrize(
    "text",
    [
        "Your request has been received, the draft is approved.",
        "Ваше обращение получено, согласовали макет.",
        "Ваше обращение получено.\n\n2\n\nПришлите договор.",
    ],
)
def test_receipt_does_not_hide_personal_details(text: str) -> None:
    got = classify.classify(_letter("Re: [#76543]", text))
    assert got.kind is ReplyKind.HUMAN, got.rule
    assert classify.stops_chain(got.kind)


@pytest.mark.parametrize("subject", ["Re: [#76543]", "Re: Calendar"])
@pytest.mark.parametrize("lang", phrases.LANGUAGES)
def test_receipt_with_personal_addition_and_deadline(subject: str, lang: str) -> None:
    receipt, _, own, _, _, promise, _, _ = EXAMPLES[lang]
    for text in (f"{receipt} {own} {promise}", f"{receipt} {promise} {own}"):
        got = classify.classify(_letter(subject, text))
        assert got.kind is ReplyKind.HUMAN, got.rule
        assert got.reason is None
        assert classify.stops_chain(got.kind)
        for stage in Stage:
            assert outcome.decide(got.kind, stage=stage).needs_review


@pytest.mark.parametrize(
    "text",
    [
        "Ваше обращение получено, согласуем дату завтра.",
        "Ваше обращение получено, перенесли встречу на пятницу.",
        "We have received your request, Tuesday works for us.",
        "Ваше обращение получено, согласуем дату завтра. Ответим в течение 48 часов.",
        "We have received your request, Tuesday works for us. We will reply shortly.",
    ],
)
def test_receipt_keeps_unlisted_personal_continuation(text: str) -> None:
    got = classify.classify(_letter("Re: [#76543]", text))
    assert got.kind is ReplyKind.HUMAN, got.rule
    assert got.reason is None
    assert classify.stops_chain(got.kind)


@pytest.mark.parametrize("lang", phrases.LANGUAGES)
def test_receipt_and_deadline_without_addition_remain_automatic(lang: str) -> None:
    receipt, _, _, _, _, promise, _, _ = EXAMPLES[lang]
    for subject, rule in (
        ("Re: [#76543]", "подтверждение заявки"),
        ("Re: Calendar", "служба обещает ответить"),
    ):
        got = classify.classify(_letter(subject, f"{receipt} {promise}"))
        assert got.kind is ReplyKind.AUTO_REPLY, got.rule
        assert got.rule == rule
        assert not classify.stops_chain(got.kind)


@pytest.mark.parametrize("subject", ["Re: [#78654]", "Re: Calendar"])
@pytest.mark.parametrize(
    "text",
    [
        "Ваше обращение получено, согласуем дату завтра, ответим в течение 48 часов.",
        "Согласуем дату завтра, ваше обращение получено, ответим в течение 48 часов.",
        "Ваше обращение получено, ответим в течение 48 часов, вторник нам подходит.",
        "Ваше обращение получено. Перенос согласован, ответим в течение 48 часов.",
        "We have received your request, Tuesday works for us, we will reply shortly.",
        "Tuesday works for us, we have received your request and will reply shortly.",
        "We have received your request and will reply shortly, Tuesday works for us.",
        "We have received your request. We will reply within 48 hours after our meeting.",
    ],
)
def test_personal_text_around_receipt_and_promise(subject: str, text: str) -> None:
    got = classify.classify(_letter(subject, text))
    assert got.kind is ReplyKind.HUMAN, got.rule
    assert got.reason is None
    assert classify.stops_chain(got.kind)
    for stage in Stage:
        decision = outcome.decide(got.kind, stage=stage)
        assert decision.stop_chain
        assert decision.needs_review


@pytest.mark.parametrize(
    "text",
    [
        "Вторник нам подходит, ваше обращение получено.",
        "Перенос встречи согласован, ваше обращение получено.",
        "Tuesday works for us, your request has been received.",
    ],
)
def test_personal_text_before_numbered_receipt(text: str) -> None:
    got = classify.classify(_letter("Re: [#78654]", text))
    assert got.kind is ReplyKind.HUMAN, got.rule
    assert got.reason is None
    assert classify.stops_chain(got.kind)


@pytest.mark.parametrize("lang", phrases.LANGUAGES)
def test_inline_receipt_and_promise_without_personal_text(lang: str) -> None:
    receipt, _, _, _, _, promise, _, _ = EXAMPLES[lang]
    text = f"{receipt.rstrip('.')}, {promise}"
    got = classify.classify(_letter("Re: [#78654]", text))
    assert got.kind is ReplyKind.AUTO_REPLY, got.rule
    assert got.rule == "подтверждение заявки"
    assert not classify.stops_chain(got.kind)


@pytest.mark.parametrize(
    ("lang", "continuation"),
    [
        ("de", "und melden uns bald"),
        ("pt", "e responderemos em breve"),
        ("pl", "i odpowiemy wkrótce"),
    ],
)
@pytest.mark.parametrize(
    ("subject", "rule"),
    [
        ("Re: Calendar", "служба обещает ответить"),
        ("Re: [#86420]", "подтверждение заявки"),
    ],
)
def test_conjunction_before_service_promise(
    lang: str, continuation: str, subject: str, rule: str
) -> None:
    receipt, _, own, _, _, _, _, _ = EXAMPLES[lang]
    start = receipt.rstrip(".")
    service = classify.classify(_letter(subject, f"{start} {continuation}."))
    assert service.kind is ReplyKind.AUTO_REPLY, service.rule
    assert service.rule == rule
    assert service.reason == rule
    assert not classify.stops_chain(service.kind)

    addition = own.rstrip(".")
    for text in (
        f"{addition}, {start} {continuation}.",
        f"{start}, {addition} {continuation}.",
        f"{start} {continuation}, {addition}.",
    ):
        human = classify.classify(_letter(subject, text))
        assert human.kind is ReplyKind.HUMAN, human.rule
        assert human.reason is None
        assert classify.stops_chain(human.kind)
        for stage in Stage:
            decision = outcome.decide(human.kind, stage=stage)
            assert decision.stop_chain
            assert decision.needs_review


@pytest.mark.parametrize(
    ("lang", "personal"),
    [
        ("en", "We will reply with the revised publication schedule within 48 hours."),
        ("de", "Wir werden innerhalb von 48 Stunden zu den Vertragsbedingungen antworten."),
        ("fr", "Nous vous répondrons au sujet du devis sous 48 heures."),
        ("es", "Responderemos sobre el nuevo contrato en las próximas 48 horas."),
        ("it", "Risponderemo sul calendario editoriale entro 48 ore."),
        ("pt", "Responderemos sobre a nova proposta em até 48 horas."),
        ("nl", "Wij zullen binnen 48 uur op het nieuwe voorstel reageren."),
        ("pl", "Odpowiemy w sprawie terminu publikacji w ciągu 48 godzin."),
        ("ru", "Ответим по условиям размещения и пришлём макет в течение 48 часов."),
    ],
)
@pytest.mark.parametrize(
    ("subject", "rule"),
    [
        ("Re: [#87322]", "подтверждение заявки"),
        ("Re: Calendar", "служба обещает ответить"),
    ],
)
def test_personal_text_inside_service_promise(
    lang: str, personal: str, subject: str, rule: str
) -> None:
    receipt, _, _, _, _, promise, _, _ = EXAMPLES[lang]
    service = classify.classify(_letter(subject, f"{receipt} {promise}"))
    assert service.kind is ReplyKind.AUTO_REPLY, service.rule
    assert service.rule == rule
    assert service.reason == rule
    assert not classify.stops_chain(service.kind)

    for separator in (". ", ", "):
        text = f"{receipt.rstrip('.')}{separator}{personal}"
        human = classify.classify(_letter(subject, text))
        assert human.kind is ReplyKind.HUMAN, human.rule
        assert human.reason is None
        assert classify.stops_chain(human.kind)
        for stage in Stage:
            decision = outcome.decide(human.kind, stage=stage)
            assert decision.stop_chain
            assert decision.needs_review


@pytest.mark.parametrize("channel", ["via email", "by email", "via e-mail", "by e-mail"])
@pytest.mark.parametrize(
    ("subject", "start", "rule"),
    [
        ("Re: Calendar", "Our support team will get back to you", "служба обещает ответить"),
        ("Re: Calendar", "Our support team will respond", "служба обещает ответить"),
        (
            "Re: [#87323]",
            "We have received your request and will reply",
            "подтверждение заявки",
        ),
        (
            "Re: Calendar",
            "We have received your request and will reply",
            "служба обещает ответить",
        ),
    ],
)
def test_email_channel_inside_service_promise(
    channel: str, subject: str, start: str, rule: str
) -> None:
    service = classify.classify(_letter(subject, f"{start} {channel} shortly."))
    assert service.kind is ReplyKind.AUTO_REPLY, service.rule
    assert service.rule == rule
    assert service.reason == rule
    assert not classify.stops_chain(service.kind)

    for detail in (
        f"{channel} with the revised publication schedule",
        f"about the proposed contract {channel}",
    ):
        human = classify.classify(_letter(subject, f"{start} {detail} shortly."))
        assert human.kind is ReplyKind.HUMAN, human.rule
        assert human.reason is None
        assert classify.stops_chain(human.kind)
        for stage in Stage:
            decision = outcome.decide(human.kind, stage=stage)
            assert decision.stop_chain
            assert decision.needs_review


@pytest.mark.parametrize(
    "followup",
    [
        "Thank you for your email",
        "Thanks for contacting Example Support",
        "Your enquiry is important to us",
        "You will be notified via email once an agent responds",
        "Our average response time is 2 business days",
        "Kind regards, Example Support Team",
    ],
)
@pytest.mark.parametrize(
    ("subject", "receipt", "rule"),
    [
        ("Re: [#87321]", "We have received your request.", "подтверждение заявки"),
        (
            "Re: Calendar",
            "We have received your request and will reply shortly.",
            "служба обещает ответить",
        ),
    ],
)
def test_service_followup_requires_complete_match(
    followup: str, subject: str, receipt: str, rule: str
) -> None:
    service = classify.classify(_letter(subject, f"{receipt} {followup}."))
    assert service.kind is ReplyKind.AUTO_REPLY, service.rule
    assert service.rule == rule
    assert not classify.stops_chain(service.kind)

    for separator in (", ", "\n"):
        text = f"{receipt} {followup}{separator}Tuesday works for us."
        human = classify.classify(_letter(subject, text))
        assert human.kind is ReplyKind.HUMAN, human.rule
        assert human.reason is None
        assert classify.stops_chain(human.kind)
        for stage in Stage:
            decision = outcome.decide(human.kind, stage=stage)
            assert decision.stop_chain
            assert decision.needs_review
