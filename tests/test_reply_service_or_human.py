"""Парные проверки служебных и человеческих писем на всех языках проекта.

В каждой паре сохраняются отправитель и тема. Меняется только текст письма,
вложение или заголовок. Служебные примеры взяты из принятого набора уведомлений.
Все дополнительные ответы синтетические.
"""

from __future__ import annotations

from dataclasses import replace

import pytest
from backend.features.core.domain import ReplyKind, Stage
from backend.features.replies import classify, outcome, phrases
from backend.features.replies.inbound import Attachment, Incoming
from tests.test_reply_ticket_receipt import DELAY_PROMISES, HELP_SURVEYS, NOTICES

# Вопрос по делу, первое лицо, извинение, передача коллеге и личное обещание.
HUMAN_TEXTS = {
    "en": (
        "Which article would you like to publish?",
        "I can approve the draft today.",
        "Sorry for the late reply.",
        "I forwarded your request to my colleague.",
        "I will reply within 48 hours after reviewing the draft.",
    ),
    "de": (
        "Welchen Artikel möchten Sie veröffentlichen?",
        "Ich kann den Entwurf heute freigeben.",
        "Entschuldigen Sie die späte Antwort.",
        "Ich habe Ihre Anfrage an meine Kollegin weitergeleitet.",
        "Ich werde nach der Prüfung innerhalb von 48 Stunden antworten.",
    ),
    "fr": (
        "Quel article souhaitez-vous publier ?",
        "Je peux valider le texte aujourd’hui.",
        "Veuillez excuser cette réponse tardive.",
        "J’ai transmis votre demande à mon collègue.",
        "Je vous répondrai sous 48 heures après lecture du texte.",
    ),
    "es": (
        "¿Qué artículo desean publicar?",
        "Yo puedo aprobar el borrador hoy.",
        "Disculpen la demora en responder.",
        "He pasado su solicitud a mi compañero.",
        "Yo responderé en las próximas 48 horas tras revisar el artículo.",
    ),
    "it": (
        "Quale articolo desiderate pubblicare?",
        "Io posso approvare la bozza oggi.",
        "Mi scuso per la risposta tardiva.",
        "Ho inoltrato la richiesta a un collega.",
        "Io risponderò entro 48 ore dopo aver letto la bozza.",
    ),
    "pt": (
        "Qual artigo desejam publicar?",
        "Eu posso aprovar o texto hoje.",
        "Desculpe a demora na resposta.",
        "Encaminhei sua solicitação a um colega.",
        "Eu responderei em até 48 horas após revisar o texto.",
    ),
    "nl": (
        "Welk artikel wilt u publiceren?",
        "Ik kan het concept vandaag goedkeuren.",
        "Excuses voor de late reactie.",
        "Ik heb uw verzoek aan mijn collega doorgestuurd.",
        "Ik zal na het lezen van de tekst binnen 48 uur reageren.",
    ),
    "pl": (
        "Który artykuł chcecie opublikować?",
        "Mogę dziś zatwierdzić tekst.",
        "Przepraszam za późną odpowiedź.",
        "Przekazałem zgłoszenie koledze.",
        "Odpowiem w ciągu 48 godzin po przeczytaniu artykułu.",
    ),
    "ru": (
        "Какую статью вы хотите разместить?",
        "Я могу согласовать текст сегодня.",
        "Извините за поздний ответ.",
        "Передал ваше обращение коллеге.",
        "Я отвечу в течение 48 часов после проверки статьи.",
    ),
}

RULES = {
    "receipt": "приём обращения службой поддержки",
    "delay": "задержка обработки обращения",
    "survey": "опрос удовлетворённости поддержкой",
    "help": "опрос удовлетворённости поддержкой",
    "promise": "служба обещает ответить",
}


def _notice(lang: str, category: str) -> str:
    receipt, delay, survey = NOTICES[lang]
    return {
        "receipt": receipt,
        "delay": delay,
        "survey": survey,
        "help": HELP_SURVEYS[lang],
        "promise": f"{delay}\n{DELAY_PROMISES[lang]}",
    }[category]


def _letter(text: str) -> Incoming:
    return Incoming(
        message_id="<pair@support.example>",
        to=("inbox@publisher.example",),
        from_email="support@publisher.example",
        subject="Re: Publication terms",
        text=text,
        headers={},
    )


def _assert_human(letter: Incoming) -> None:
    got = classify.classify(letter)
    assert got.kind is ReplyKind.HUMAN, got.rule
    assert got.reason is None
    assert classify.stops_chain(got.kind)
    for stage in Stage:
        assert outcome.decide(got.kind, stage=stage).stop_chain


def _assert_service(letter: Incoming, rule: str) -> None:
    got = classify.classify(letter)
    assert got.kind is ReplyKind.AUTO_REPLY, got.rule
    assert got.rule == rule
    assert got.reason == rule
    assert not classify.stops_chain(got.kind)
    for stage in Stage:
        decision = outcome.decide(got.kind, stage=stage)
        assert not decision.stop_chain
        assert not decision.needs_review


def test_pairs_cover_every_project_language() -> None:
    for examples in (HUMAN_TEXTS, NOTICES, HELP_SURVEYS, DELAY_PROMISES):
        assert set(examples) == set(phrases.LANGUAGES)
    assert all(len(row) == 5 and all(row) for row in HUMAN_TEXTS.values())


@pytest.mark.parametrize("lang", phrases.LANGUAGES)
@pytest.mark.parametrize("category", tuple(RULES))
def test_service_and_similar_human_reply(lang: str, category: str) -> None:
    question, personal, apology, forwarded, promise = HUMAN_TEXTS[lang]
    text = _notice(lang, category)
    service = _letter(text)
    _assert_service(service, RULES[category])

    # У личного обещания срок сохраняется, но отвечает сам корреспондент.
    human = {
        "receipt": f"{text}\n{forwarded}",
        "delay": f"{apology}\n{text}",
        "survey": f"{text}\n{question}",
        "help": f"{personal}\n{text}",
        "promise": f"{NOTICES[lang][1]}\n{promise}",
    }[category]
    _assert_human(replace(service, text=human))


@pytest.mark.parametrize("lang", phrases.LANGUAGES)
@pytest.mark.parametrize("category", ["receipt", "delay", "survey", "help"])
@pytest.mark.parametrize("index", range(4), ids=["question", "personal", "apology", "colleague"])
def test_human_context_around_notice(lang: str, category: str, index: int) -> None:
    text = _notice(lang, category)
    answer = HUMAN_TEXTS[lang][index]
    for body in (f"{text}\n{answer}", f"{answer}\n{text}", f"{answer}\n\n> {text}"):
        _assert_human(_letter(body))


@pytest.mark.parametrize("lang", phrases.LANGUAGES)
@pytest.mark.parametrize("category", tuple(RULES))
def test_price_and_attachment_keep_the_reply_human(lang: str, category: str) -> None:
    text = _notice(lang, category)
    service = _letter(text)
    _assert_service(service, RULES[category])
    priced = replace(service, text=f"{text}\n175 EUR")
    _assert_human(priced)
    if category == "promise":
        assert classify.classify(priced).rule == "сумма в тексте важнее фразы"
    price_file = Attachment(name="rates.pdf", size=9000, content_type="application/pdf")
    attached = replace(service, attachments=(price_file,))
    assert attached.has_price_file
    _assert_human(attached)


@pytest.mark.parametrize("lang", phrases.LANGUAGES)
@pytest.mark.parametrize("category", tuple(RULES))
@pytest.mark.parametrize(
    ("name", "value", "sign"),
    [
        ("Auto-Submitted", "auto-replied", "Auto-Submitted: auto-replied"),
        ("Precedence", "bulk", "Precedence: bulk"),
        ("X-Autoreply", "yes", "X-Autoreply"),
        ("X-Autorespond", "yes", "X-Autorespond"),
    ],
)
def test_machine_headers_take_priority(
    lang: str, category: str, name: str, value: str, sign: str
) -> None:
    text = _notice(lang, category)
    plain = _letter(text)
    priced = replace(plain, text=f"{text}\n175 EUR")
    _assert_human(priced)
    for letter in (plain, priced):
        signed = replace(letter, headers={name: value})
        got = classify.classify(signed)
        assert got.kind is ReplyKind.AUTO_REPLY
        assert got.rule == classify.BY_HEADERS
        assert got.sign == sign
        assert got.reason == f"{classify.BY_HEADERS} ({sign})"
        assert not classify.stops_chain(got.kind)


@pytest.mark.parametrize(
    "text",
    [
        "I forwarded the draft to our support team and will reply within 48 hours.",
        "Ich habe den Entwurf an unser Support-Team geschickt und werde bald antworten.",
        "Я передал статью коллеге. Наша служба поддержки ответит в течение 48 часов.",
    ],
)
def test_first_person_prevents_a_false_service_promise(text: str) -> None:
    _assert_human(_letter(text))
