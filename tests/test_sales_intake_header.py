"""Распознавание заголовка сохраняет первый адрес и номера строк файла."""

from __future__ import annotations

import pytest
from backend.features.sales import intake
from backend.features.sales.columns import LeadField


def _table(text: str) -> intake.Table:
    return intake.read_bytes(text.encode(), "leads.csv")


def test_role_in_first_record_keeps_the_lead_before_and_after_mapping() -> None:
    table = _table("Role; First@ACME.example.test \nEditor;second@beta.example.test\n")
    found = intake.preview(table)

    assert found.header is False
    assert found.needs_mapping is True
    assert found.mapping == {}
    assert found.rows == 2
    assert found.columns == ["колонка 1", "колонка 2"]
    assert found.sample == [
        ["Role", " First@ACME.example.test "],
        ["Editor", "second@beta.example.test"],
    ]

    mapped = intake.preview(table, {LeadField.POSITION: 0, LeadField.EMAIL: 1})
    assert mapped.header is False
    assert mapped.problems == []
    assert mapped.leads == [
        intake.Lead(1, "first@acme.example.test", "acme.example.test", position="Role"),
        intake.Lead(2, "second@beta.example.test", "beta.example.test", position="Editor"),
    ]


def test_single_lead_with_a_column_name_is_not_an_empty_file() -> None:
    table = _table("first@acme.example.test;Role\n")
    found = intake.preview(table, {LeadField.EMAIL: 0, LeadField.POSITION: 1})

    assert found.header is False
    assert (found.rows, found.rejected) == (1, 0)
    assert found.leads == [
        intake.Lead(1, "first@acme.example.test", "acme.example.test", position="Role"),
    ]


@pytest.mark.parametrize("titles", ["Почта;Должность", "Email;Role"])
def test_recognized_headers_keep_physical_line_numbers(titles: str) -> None:
    table = _table(f"{titles}\nfirst@acme.example.test;Editor\n\nbad;Writer\n")
    found = intake.preview(table)

    assert found.header is True
    assert found.mapping == {LeadField.EMAIL: 0, LeadField.POSITION: 1}
    assert (found.rows, found.rejected) == (2, 1)
    assert found.leads == [
        intake.Lead(2, "first@acme.example.test", "acme.example.test", position="Editor"),
    ]
    assert found.problems == [intake.Problem(4, "не адрес почты", "bad")]


def test_headerless_file_keeps_original_rejection_line() -> None:
    table = _table("first@acme.example.test;Role\n\nbad;Editor\n")
    found = intake.preview(table, {LeadField.EMAIL: 0})

    assert found.header is False
    assert (found.rows, found.rejected) == (2, 1)
    assert [lead.line for lead in found.leads] == [1]
    assert found.problems == [intake.Problem(3, "не адрес почты", "bad")]


def test_explicit_header_can_override_an_address_in_the_first_row() -> None:
    table = _table("first@acme.example.test;Role\nsecond@beta.example.test;Editor\n")
    found = intake.preview(table, {LeadField.EMAIL: 0}, header=True)

    assert found.header is True
    assert found.rows == 1
    assert found.columns == ["first@acme.example.test", "Role"]
    assert [(lead.line, lead.email) for lead in found.leads] == [(2, "second@beta.example.test")]
    assert found.problems == []


def test_explicit_no_header_keeps_recognized_titles_as_data() -> None:
    table = _table("Email;Role\nfirst@acme.example.test;Editor\n")
    found = intake.preview(table, {LeadField.EMAIL: 0}, header=False)

    assert found.header is False
    assert (found.rows, found.rejected) == (2, 1)
    assert found.problems == [intake.Problem(1, "не адрес почты", "Email")]
    assert [(lead.line, lead.email) for lead in found.leads] == [(2, "first@acme.example.test")]
