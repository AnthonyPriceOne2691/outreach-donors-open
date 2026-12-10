"""Тексты писем лиду рекламодателя без человека (`letters/lead_letter_texts.py`, 02.12.2026).

Шаблон без проверки — текстовый файл: разбираться он перестанет молча, а заметит это первое письмо.
Проверяется не текст (он черновик и ждёт согласования), а то, что делает его письмом: все файлы
разбираются своим набором зон, все зоны неизменяемые, подпись — имя и почтовый адрес отправителя;
в письме нет ни цены донора, ни метрик провайдера, ни найденной ссылки, и собирается оно без дыр.
И черновик закрыт: пока текст не утверждён, шапка файла говорит это словами. Переспрос пустого
ответа английский и уходит только после английского первого письма рассылки (10.12.2026).
"""

from __future__ import annotations

import re
from collections.abc import Callable

import pytest
from backend.features.letters import compose, guards, lead_letter_texts
from backend.features.letters.template import (
    ADVERTISER_PATH,
    NICHE_PATH,
    Spec,
    Template,
    TemplateError,
    ZoneKind,
    parse,
)
from tests.conftest import FILLED

#: Письмо → его текст, требования к нему и файл.
LETTERS: dict[str, tuple[Callable[[], Template], Spec, str]] = {
    "clarify": (
        lead_letter_texts.clarify,
        lead_letter_texts.CLARIFY,
        lead_letter_texts.CLARIFY_PATH.read_text(encoding="utf-8"),
    ),
    "reminder": (
        lead_letter_texts.reminder,
        lead_letter_texts.REMINDER,
        lead_letter_texts.REMINDER_PATH.read_text(encoding="utf-8"),
    ),
    "empty-ask": (
        lead_letter_texts.empty_ask,
        lead_letter_texts.EMPTY_ASK,
        lead_letter_texts.EMPTY_ASK_PATH.read_text(encoding="utf-8"),
    ),
}
NAMES = sorted(LETTERS)


@pytest.mark.parametrize("name", NAMES)
def test_it_parses_with_its_zones_and_none_goes_to_the_model(name: str) -> None:
    """Модель сюда не зовут, как и в добивки: письмо уходит в начатый разговор неизменным."""
    load, spec, _ = LETTERS[name]
    letter = load()

    assert {zone.name for zone in letter.zones} == set(spec.zones)
    assert letter.of_kind(ZoneKind.REWRITE) == ()
    assert not spec.corridor


@pytest.mark.parametrize("name", NAMES)
def test_signed_with_the_name_and_the_postal_address_and_nothing_else_is_put_in(name: str) -> None:
    """Подпись — как у всех писем: имя и почтовый адрес отправителя. Найденной ссылки нет, как и в
    добивках: она в первом письме, процитированном в ветке, а лучшая ссылка при пересчёте обхода
    меняется."""
    letter = LETTERS[name][0]()

    assert "{{sender_name}}" in letter.zone("signature").text
    assert "{{postal_address}}" in letter.zone("signature").text
    assert letter.placeholders() == {"sender_name", "postal_address"}


@pytest.mark.parametrize("name", NAMES)
def test_no_donor_price_and_no_provider_metrics(name: str) -> None:
    """Те же запреты, что у оффера рекламодателю: названная чужая цена — претензия площадки и
    вопрос об источнике; метрики провайдера — нарушение его правил, и платит за него ключ."""
    letter = LETTERS[name][0]()
    text = f"{letter.subject}\n{letter.body}"

    assert not re.search(r"[$€£]\s?\d|\b\d+\s?(?:USD|EUR|GBP)\b", text)
    assert not re.search(r"\b(?:DR|domain rating|traffic|backlinks?)\b", text, re.I)
    assert guards.metrics_leak(text) is None


@pytest.mark.usefixtures("filled_legal")
@pytest.mark.parametrize("name", NAMES)
def test_it_renders_without_holes(name: str) -> None:
    rendered = compose.render(LETTERS[name][0](), compose.values_for(host="lead.example.test"))
    body = rendered.body

    guards.assert_letter_clean(rendered.subject, body)
    assert compose.unset_in(body) == []
    assert body.startswith("Hi,\n\n")
    assert body.endswith(
        f"Best regards,\n{FILLED['OUTREACH_SENDER_NAME']}\n{FILLED['OUTREACH_POSTAL_ADDRESS']}"
    )


@pytest.mark.parametrize("name", NAMES)
def test_a_missing_or_rewritable_zone_is_refused(name: str) -> None:
    """Набор зон держит разбор: абзац, выпавший из файла, или зона, отданная модели, — отказ при
    чтении, а не письмо без абзаца у адресата."""
    _, spec, source = LETTERS[name]
    without_ask = re.sub(r"\[ask\] fixed\n[^\[]*", "", source)
    rewritable = source.replace("[ask] fixed", "[ask] rewrite")

    with pytest.raises(TemplateError, match="нет обязательных зон: ask"):
        parse(without_ask, spec)
    with pytest.raises(TemplateError, match="Зона «ask» объявлена как rewrite"):
        parse(rewritable, spec)


@pytest.mark.parametrize("name", NAMES)
def test_the_header_says_whether_the_text_is_approved(name: str) -> None:
    """Неутверждённый текст закрыт (`APPROVED`), и шапка файла говорит это словами: открыть письмо —
    правка флага вместе с утверждённым текстом и его шапкой, одним ревью."""
    source = LETTERS[name][2]
    header = "\n".join(line for line in source.splitlines() if line.startswith("#"))
    approved = "Текст утверждён" in header and "`lead_letter_texts.APPROVED`" in header

    assert approved is lead_letter_texts.APPROVED[name]


def test_every_letter_has_its_gate() -> None:
    assert set(lead_letter_texts.APPROVED) == set(LETTERS)


#: Свой текст первого письма рассылки на другом языке — выдуманный, в формате шаблона.
GERMAN = """subject: Ihre gesponserten Artikel

[greeting] fixed
Hallo,

[intro] rewrite
ich habe Ihren gesponserten Beitrag auf {{example_host}} gesehen und melde mich kurz.

[offer] fixed
Wir vermitteln solche Platzierungen für Marken zu Agenturpreisen, die meist unter den Preisen
der Verlage liegen. Mit freundlichen Grüßen
"""
SPANISH = """subject: Sus artículos patrocinados
[intro] rewrite
Hola, he visto su artículo patrocinado en {{example_host}}. Organizamos colocaciones como estas
para marcas con tarifas de agencia, normalmente más bajas que las de los editores.
"""
RUSSIAN = """subject: Ваши статьи
[intro] rewrite
Здравствуйте! Мы размещаем такие статьи для брендов по ценам агентства.
"""


@pytest.mark.parametrize(
    ("stored", "english"),
    [
        (None, True),
        ("", True),
        (ADVERTISER_PATH.read_text(encoding="utf-8"), True),
        (NICHE_PATH.read_text(encoding="utf-8"), True),
        (GERMAN, False),
        (SPANISH, False),
        (RUSSIAN, False),
        # Латиница, но частых английских слов меньше трёх — сомнение, а значит «нет».
        ("subject: Hi\n[intro] rewrite\nHi {{example_host}}, nice site.", False),
    ],
)
def test_the_ask_follows_only_an_english_first_letter(stored: str | None, english: bool) -> None:
    """Переспрос пустого ответа — по-английски: своего текста у рассылки нет — первое письмо
    английское по умолчанию этапа; свой текст на другом языке переспрос не пускает."""
    assert lead_letter_texts.english(stored) is english
