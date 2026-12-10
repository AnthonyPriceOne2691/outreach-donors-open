"""Пустой ответ рекламодателя — узнавание (`replies/empty_reply.py`, 10.12.2026).

Пустой — только наверняка: по нему уйдёт письмо «ваш ответ пришёл пустым», и назвать пустым ответ со
словами хуже, чем пропустить пустой. Проверяется каждое правило: одна цитата, одна подпись после
«-- », мобильная приписка над цитатой, невидимые знаки, Outlook без меток, ответ одной разметкой —
пустые; слово, «?», подпись без «-- », файл, свои слова в теме, ответ между шапкой цитаты и строками
«>» и между строк Outlook — нет. Данные — выдуманные, домены — `example.org` и `.example.test`.
"""

from __future__ import annotations

import pytest
from backend.features.replies.empty_reply import LINE, Ours, is_empty, marked

OUR_BODY = (
    "Hi,\n\n"
    "I noticed your sponsored article on news.example.org about garden tools.\n\n"
    "We arrange placements like these for brands at agency rates, which are usually lower than "
    "what publishers quote brands directly.\n\n"
    "Best regards,\nMax Smith\n1 Example Street, Springfield"
)
OURS = Ours(subjects=("Your sponsored post on news.example.org",), bodies=(OUR_BODY,))
SUBJECT = "Re: Your sponsored post on news.example.org"
HEADER = "On Mon, 7 Dec 2026 at 09:00, Max Smith <max@offers.example.test> wrote:"
QUOTE = HEADER + "\n" + "\n".join(f"> {line}" for line in OUR_BODY.splitlines())
#: Наше письмо в ответе из Outlook: шапка полями и текст без меток «>», строки перенесены по-своему.
OUTLOOK = (
    "From: Max Smith <max@offers.example.test>\n"
    "Sent: Monday, December 7, 2026 09:00\n"
    "To: Anna <anna@brand.example.test>\n"
    "Subject: Your sponsored post on news.example.org\n\n"
    "Hi,\n\n"
    "I noticed your sponsored article on news.example.org about garden tools.\n\n"
    "We arrange placements like these for brands at agency rates, which are usually lower\n"
    "than what publishers quote brands directly.\n\n"
    "Best regards,\nMax Smith\n1 Example Street, Springfield\n"
)
#: Ответ одной разметкой (телефон, веб-почта): цитата — в блоке Gmail.
HTML = (
    '<div dir="ltr"><br></div><div class="gmail_quote"><div dir="ltr" class="gmail_attr">'
    "On Mon, 7 Dec 2026 at 09:00, Max Smith &lt;max@offers.example.test&gt; wrote:<br></div>"
    '<blockquote class="gmail_quote"><p>Hi,</p><p>I noticed your sponsored article on '
    "news.example.org about garden tools.</p></blockquote></div>"
)


def empty(body: str, *, subject: str | None = SUBJECT, attachments: int = 0) -> bool:
    return is_empty(body, subject=subject, attachments=attachments, ours=OURS)


@pytest.mark.parametrize(
    "body",
    [
        QUOTE,
        "-- \nAnna Ro\nMarketing lead, Brand\n+1 555 0100",
        f"Sent from my iPhone\n\n{QUOTE}",
        f"\u200b\u00a0\n\n{QUOTE}\n\u2060",
        f"-- \nAnna Ro\n\n{QUOTE}",
        OUTLOOK,
        HTML,
        "",
    ],
    ids=[
        "одна цитата",
        "одна подпись после «-- »",
        "приписка телефона и цитата",
        "невидимые знаки",
        "подпись и цитата",
        "Outlook без меток",
        "одна разметка",
        "ничего",
    ],
)
def test_nothing_of_their_own_is_empty(body: str) -> None:
    assert empty(body)


@pytest.mark.parametrize(
    "body",
    [
        f"Yes\n\n{QUOTE}",
        f"?\n\n{QUOTE}",
        f"Anna Ro\nMarketing lead, Brand\n\n{QUOTE}",
        f"{HEADER}\nWe pay 300 USD per article\n> Hi,\n> I noticed",
        f"{QUOTE}\n\nWe could do two articles a month.",
        OUTLOOK.replace("Best regards,", "Our budget is 500 EUR a month.\n\nBest regards,"),
        HTML.replace('<div dir="ltr"><br></div>', '<div dir="ltr">We are interested<br></div>'),
    ],
    ids=[
        "одно слово",
        "один «?»",
        "подпись без «-- » — текст",
        "между шапкой и строками «>»",
        "ответ снизу",
        "между строк Outlook",
        "слова в разметке",
    ],
)
def test_any_word_of_their_own_is_an_answer(body: str) -> None:
    assert not empty(body)


def test_any_file_is_an_answer() -> None:
    """Файл — ответ, даже не сохранённый: прайс приходит вложением чаще, чем текстом."""
    assert not empty(QUOTE, attachments=1)


@pytest.mark.parametrize(
    ("subject", "is_ours"),
    [
        (SUBJECT, True),
        ("AW: WG: Your sponsored post on news.example.org", True),
        ("RE[2]: Fwd: your SPONSORED post on news.example.org", True),
        ("Odp: Your sponsored post on news.example.org", True),
        ("", True),
        (None, True),
        ("Re: Your sponsored post - our price list", False),
        ("Price list", False),
    ],
)
def test_their_own_words_in_the_subject_are_an_answer(subject: str | None, is_ours: bool) -> None:
    """Приставки ответа и пересылки на языках почт — не слова человека; свои слова в теме — уже
    ответ."""
    assert empty(QUOTE, subject=subject) is is_ours


def test_without_our_letters_only_an_empty_subject_is_ours() -> None:
    assert is_empty(QUOTE, subject="", attachments=0, ours=Ours())
    assert not is_empty(QUOTE, subject=SUBJECT, attachments=0, ours=Ours())


def test_the_mark_is_the_advertisers_snapshot_only() -> None:
    snapshot = {"stage": "advertisers", "empty": True, "line": LINE}

    assert marked(snapshot)
    assert not marked(None)
    assert not marked({"stage": "advertisers", "kind": "other"})
    assert not marked({**snapshot, "stage": "sales"})
