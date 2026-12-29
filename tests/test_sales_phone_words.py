"""Телефоны из собственных слов лида и авторство в передаче. Данные синтетические."""

from __future__ import annotations

from datetime import timedelta

import pytest
from backend.features.sales import handoff, handoff_card, handoff_text
from backend.features.sales.models import HandoffKommo
from backend.features.sales.reply_kind import QUOTED_ONLY, phones_of
from sqlalchemy.ext.asyncio import AsyncSession
from tests.test_sales_handoff_rows import SENT_AT, answer, sales_dialog
from tests.test_sales_switch import sales_switched_on

__all__ = ["sales_switched_on"]

FIRST = "020 7946 0101"
SECOND = "020 7946 0102"


@pytest.mark.parametrize("label", ["Fax:", "FAX", "Факс:", "Telefax:"])
def test_fax_is_not_a_contact_number(label: str) -> None:
    text = f"Phone: {FIRST} | {label} {SECOND}"
    numbers, notes = phones_of((FIRST, SECOND), text)
    assert numbers == (FIRST,)
    assert notes


@pytest.mark.parametrize("label", ["(fax)", "(Факс)", "FAX", "telefax"])
def test_fax_after_number_preserves_neighbour(label: str) -> None:
    text = f"{FIRST} {label} | Phone: {SECOND}"
    numbers, notes = phones_of((FIRST, SECOND), text)
    assert numbers == (SECOND,)
    assert notes


def test_fax_prefix_after_phone_does_not_hide_phone() -> None:
    text = f"Phone: {FIRST} Fax: {SECOND}"
    numbers, notes = phones_of((FIRST, SECOND), text)
    assert numbers == (FIRST,)
    assert notes


@pytest.mark.parametrize("prefix", ["+49 (30) ", "+49 [30] ", "+49 (30) - "])
def test_fax_subscriber_part_is_not_a_contact(prefix: str) -> None:
    subscriber = "12345678"
    fax = prefix + subscriber
    text = f"Fax: {fax} | Phone: {SECOND}"
    numbers, notes = phones_of((subscriber, SECOND), text)
    assert numbers == (SECOND,)
    assert notes
    assert phones_of((subscriber,), text)[0] == ()
    assert phones_of((fax, SECOND), text)[0] == (SECOND,)
    assert phones_of((fax,), f"Phone: {fax}") == ((fax,), ())


@pytest.mark.parametrize("suffix", [". 2 сайта", " – 3 PM", " — 11:30 am", " - 9 p.m."])
def test_number_before_another_sentence_or_time(suffix: str) -> None:
    phone = "+7 (495) 000-00-00"
    assert phones_of((phone,), f"Телефон: {phone}{suffix}") == ((phone,), ())


@pytest.mark.parametrize("suffix", ["123", ".42", " - 42", " – 3", " 1234"])
def test_extra_digits_still_make_the_number_incomplete(suffix: str) -> None:
    numbers, notes = phones_of((FIRST,), FIRST + suffix)
    assert numbers == ()
    assert notes


def test_extension_cannot_come_from_another_number() -> None:
    text = f"Phone: {FIRST}. 2 сайта. Phone: {SECOND} ext. 32"
    assert phones_of((FIRST,), text) == ((FIRST,), ())
    assert phones_of((f"{FIRST} ext. 32",), text)[0] == ()
    assert phones_of((SECOND,), text) == ((f"{SECOND} ext. 32",), ())


def test_exact_number_is_preferred_when_also_listed_with_extension() -> None:
    complete = f"{FIRST} ext. 32"
    text = f"Office: {complete}\nDirect: {FIRST}"
    assert phones_of((FIRST,), text) == ((FIRST,), ())
    assert phones_of((complete,), text) == ((complete,), ())


def test_multiple_separators_do_not_hide_missing_digits() -> None:
    number = "+49 (30) 12345678 - 42"
    assert phones_of(("+49 (30) 12345678",), number)[0] == ()
    assert phones_of(("12345678 - 42",), number)[0] == ()
    assert phones_of((number,), number) == ((number,), ())


def test_subscriber_part_can_be_given_separately() -> None:
    subscriber = "12345678"
    text = f"Fax: +49 (30) {subscriber}\nPhone: {subscriber} ext. 32"
    assert phones_of((subscriber,), text) == ((f"{subscriber} ext. 32",), ())


def test_fax_label_belongs_to_one_occurrence() -> None:
    text = f"Fax: {FIRST}\nPhone: {FIRST} ext. 32"
    assert phones_of((FIRST,), text) == ((f"{FIRST} ext. 32",), ())


@pytest.mark.parametrize("quote", [f"> Call {FIRST}", f"-----Original Message-----\n{FIRST}"])
def test_quoted_phone_is_not_the_leads(quote: str) -> None:
    assert phones_of((FIRST,), quote) == ((), (QUOTED_ONLY,))
    numbers, notes = phones_of((FIRST, SECOND), f"Call {SECOND}\n{quote}")
    assert numbers == (SECOND,)
    assert notes


@pytest.mark.parametrize("suffix", [" ext. 123", " доб. 456", " x42", " extension 019"])
def test_extension_stays_with_its_number(suffix: str) -> None:
    complete = FIRST + suffix
    text = f"Call me\n-- \n{complete}"
    assert phones_of((FIRST,), text) == ((complete,), ())
    assert phones_of((complete,), text) == ((complete,), ())
    assert phones_of((f"{FIRST} ext. 999",), text)[0] == ()


@pytest.mark.parametrize("separator", [" / ", "/", "\n", "; ", ", "])
def test_two_local_numbers_do_not_gain_a_country_code(separator: str) -> None:
    text = FIRST + separator + SECOND
    assert phones_of((text,), text) == ((FIRST, SECOND), ())
    assert phones_of((FIRST, SECOND), text) == ((FIRST, SECOND), ())
    assert phones_of((f"+44 {FIRST}",), text)[0] == ()


def test_two_international_numbers_and_one_extension() -> None:
    first = "+44 20 7946 0101"
    second = "+44 20 7946 0102"
    text = f"{first} ext. 24 / {second}"
    assert phones_of((text,), text) == ((f"{first} ext. 24", second), ())
    assert phones_of((first, second), text) == ((f"{first} ext. 24", second), ())
    assert phones_of((first,), text) == ((f"{first} ext. 24",), ())
    assert phones_of((second,), text) == ((second,), ())
    assert phones_of((first, second), f"{first} {second}") == ((first, second), ())


@pytest.mark.parametrize("suffix", [" доб. 34", " ext. 24", " x17"])
def test_local_number_after_extension(suffix: str) -> None:
    text = f"{FIRST}{suffix}/{SECOND}"
    assert phones_of((text,), text) == ((FIRST + suffix, SECOND), ())
    assert phones_of((FIRST, SECOND), text) == ((FIRST + suffix, SECOND), ())
    assert phones_of((SECOND,), text) == ((SECOND,), ())


@pytest.mark.parametrize("separator", [", ", "; ", " | ", "\n"])
@pytest.mark.parametrize("first", ["030/12345678", "030 / 12345678 ext. 24"])
def test_city_code_inside_a_pair(first: str, separator: str) -> None:
    text = first + separator + SECOND
    assert phones_of((text,), text) == ((first, SECOND), ())
    assert phones_of((first, SECOND), text) == ((first, SECOND), ())
    assert phones_of(("12345678",), text)[0] == ()
    assert phones_of((SECOND,), text) == ((SECOND,), ())


def test_city_code_in_both_numbers() -> None:
    first = "030/12345678"
    second = "040/87654321"
    text = f"{first}, {second}"
    assert phones_of((text,), text) == ((first, second), ())
    assert phones_of(("12345678", "87654321"), text)[0] == ()


def test_city_code_cannot_be_dropped() -> None:
    text = "030/12345678"
    assert phones_of((text,), text) == ((text,), ())
    assert phones_of(("12345678",), text)[0] == ()
    assert phones_of(("12345678",), "030 / 12345678")[0] == ()
    assert phones_of(("12345678",), "12345678/42")[0] == ()


@pytest.mark.parametrize("same_author", [False, True])
async def test_phone_authors_in_message_and_note(session: AsyncSession, same_author: bool) -> None:
    first_sender = "one@acme.example.test"
    second_sender = first_sender.upper() if same_author else "two@acme.example.test"
    dialog = await sales_dialog(session, email=first_sender, text=FIRST)
    dialog.reply.model_parse = {"stage": "sales", "phones": [FIRST]}
    other = await answer(
        session,
        dialog.thread,
        dialog.message,
        SECOND,
        at=SENT_AT + timedelta(days=2),
        sender=second_sender,
    )
    other.model_parse = {"stage": "sales", "phones": [SECOND]}
    await session.flush()
    row = await handoff.start(session, dialog.thread.id, enqueue=lambda _id: None)
    card = await handoff_card.card_of(session, row)
    expected = (
        f"Телефон: {FIRST}, {SECOND}"
        if same_author
        else f"Телефон: {FIRST} ({first_sender}), {SECOND} ({second_sender})"
    )
    message = handoff_text.message(None, row.thread_id, HandoffKommo.OFF, phones=card.phones)
    assert message.splitlines()[-1] == expected
    assert handoff_text.note(card).splitlines()[2] == expected
