"""Приём лидов не склеивает части адреса и сохраняет номера строк CSV."""

from __future__ import annotations

import pytest
from backend.features.sales import intake


@pytest.mark.parametrize(
    "cell",
    [
        "iv an@acme.example.test",
        "Ivan.Petrov @ACME.example.test",
        "ivan@ac me.example.test",
        "iv\tan@acme.example.test",
        "ivan@acme.\nexample.test",
        "ivan@acme.example.test maria@beta.example.test",
    ],
    ids=["local", "before-at", "domain", "tab", "newline", "two-addresses"],
)
def test_internal_space_rejects_only_the_bad_row(cell: str) -> None:
    text = f'email\nfirst@acme.example.test\n"{cell}"\nlast@beta.example.test\n'
    found = intake.preview(intake.read_bytes(text.encode(), "leads.csv"))

    assert (found.rows, found.rejected) == (3, 1)
    assert found.problems == [intake.Problem(3, "в адресе пробел", cell)]
    assert [(lead.line, lead.email) for lead in found.leads] == [
        (2, "first@acme.example.test"),
        (4 + cell.count("\n"), "last@beta.example.test"),
    ]


def test_spaces_at_the_edges_are_trimmed_before_validation() -> None:
    data = b'email\n" \tIvan.Petrov@ACME.example.test\t "\n'
    found = intake.preview(intake.read_bytes(data, "leads.csv"))

    expected = intake.Lead(2, "ivan.petrov@acme.example.test", "acme.example.test")
    assert found.problems == []
    assert found.rejected == 0
    assert found.leads == [expected]


def test_two_comma_separated_addresses_in_one_cell_are_rejected() -> None:
    cell = "first@acme.example.test,second@beta.example.test"
    data = f'email\n"{cell}"\n'.encode()
    found = intake.preview(intake.read_bytes(data, "leads.csv"))

    assert found.leads == []
    assert found.problems == [intake.Problem(2, "не адрес почты", cell)]
    assert (found.rows, found.rejected) == (1, 1)
