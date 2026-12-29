"""Проверка выбранного письма перед записью в очередь продаж."""

from __future__ import annotations

import pytest
from backend.features.letters import compose
from backend.features.sales import corridor, letter, queue
from backend.features.sales.sender import Sender

SENDER = Sender(
    values={"sender_name": "Test", "signature": "Team", "physical_address": "Office"},
)


def _tried(subject: str, body: str) -> corridor.Tried:
    message = compose.Letter(subject=subject, body=body, plain_body=body)
    return corridor.Tried(letter=message, differences=(0.2,), tokens=0)


def test_signed_checks_subject_after_body(monkeypatch: pytest.MonkeyPatch) -> None:
    checked: list[str] = []
    original = letter.problem

    def check_body(body: str, found: Sender) -> str | None:
        checked.append(body)
        return original(body, found)

    monkeypatch.setattr(letter, "problem", check_body)
    tried = _tried("Hello {{name}}", "Text")

    result = queue._signed(tried, SENDER)

    assert checked == ["Text\n\nTeam\n\nOffice"]
    assert result == "в теме письма подстановка без значения: {{name}}"


def test_signed_reports_body_problem_before_subject() -> None:
    tried = _tried("Hello {{name}}", "Visit {{site}}")

    assert queue._signed(tried, SENDER) == "в письме подстановка без значения: {{site}}"


def test_signed_preserves_valid_subject_and_body() -> None:
    result = queue._signed(_tried("Hello", "Text"), SENDER)

    assert isinstance(result, compose.Letter)
    assert result.subject == "Hello"
    assert result.body == "Text\n\nTeam\n\nOffice"
    assert result.plain_body == "Text"
