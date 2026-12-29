"""Проверка выбранного письма перед записью в очередь продаж."""

from __future__ import annotations

import pytest
from backend.features.core.models.outreach import MessageModel
from backend.features.letters import compose
from backend.features.letters.sending import NotReadyError
from backend.features.sales import chain_text, corridor, letter, mail, queue
from backend.features.sales.sender import Sender
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from tests import test_sales_send_world as w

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


def _rendered_subject(spare: str, name: str = "") -> str:
    template = chain_text.step_template(
        step=1,
        language="en",
        subject=f"{{{{name|{spare}}}}} Test question",
        body="[intro] rewrite\nThis is a made-up question for a test only.",
    )
    return letter.rendered(template, {"name": name}).subject


@pytest.mark.parametrize("prefix", ["Re:", "Fwd:", "RE[2]:", "Отв:"])
def test_signed_rejects_reply_prefix_from_spare_name(prefix: str) -> None:
    """№2705. При пустом имени приставка появляется после проверки шаблона."""
    subject = _rendered_subject(prefix)
    assert subject == f"{prefix} Test question"
    result = queue._signed(_tried(subject, "Text"), SENDER)
    assert isinstance(result, str)
    assert f"начинается с «{prefix}»" in result
    assert "выдаёт первое письмо за ответ или пересылку" in result
    assert "соберите очередь заново" in result

    with pytest.raises(chain_text.ChainError) as refused:
        chain_text.step_template(step=1, language="en", subject=subject, body=w.FIRST_BODY)
    assert f"начинается с «{prefix}»" in str(refused.value)


@pytest.mark.parametrize(
    ("spare", "name", "expected"),
    [("Hello", "", "Hello Test question"), ("Re:", "Alex", "Alex Test question")],
)
def test_signed_accepts_ordinary_rendered_subject(spare: str, name: str, expected: str) -> None:
    subject = _rendered_subject(spare, name)
    result = queue._signed(_tried(subject, "Text"), SENDER)
    assert isinstance(result, compose.Letter)
    assert result.subject == expected


@pytest.mark.parametrize("prefix", ["Re:", "Fwd:"])
async def test_send_check_rejects_reply_prefix_in_queued_first_letter(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, prefix: str
) -> None:
    world = await w.world(session, monkeypatch)
    await w.lead(session, world.hypothesis_id, "alex@subject.example.test")
    report = await queue.build(
        session, w.CorridorRewriter(), hypothesis_id=world.hypothesis_id, limit=1
    )
    assert report.prepared == 1
    statement = select(MessageModel).where(MessageModel.campaign_id == report.campaign_id)
    [message] = await session.scalars(statement)
    await mail.check(session, message)

    message.subject = _rendered_subject(prefix)
    await session.flush()
    await session.refresh(message)
    assert message.subject == f"{prefix} Test question"
    with pytest.raises(NotReadyError) as refused:
        await mail.check(session, message)
    assert f"начинается с «{prefix}»" in str(refused.value)
    assert "выдаёт первое письмо за ответ или пересылку" in str(refused.value)
