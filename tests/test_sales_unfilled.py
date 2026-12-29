"""Незаполненные подстановки в готовых письмах продаж, сборка и отправка."""

from __future__ import annotations

import pytest
from backend.features.core import stages
from backend.features.core.domain import Stage
from backend.features.core.models.outreach import MessageModel
from backend.features.letters.chain import ANSWER_STEP, FIRST_STEP
from backend.features.letters.sending import NotReadyError
from backend.features.sales import chain_text, letter, mail, queue
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from tests import test_sales_send_world as w
from tests.test_sales_send import _queued

MARKERS = ("{{name}}", "{name}", "[Name]", "<name>", "%name%", "YOUR_NAME")


@pytest.mark.parametrize("marker", MARKERS)
def test_unfilled_in_finished_text(marker: str) -> None:
    found = chain_text.UNFILLED.search(f"Hello {marker}, thank you.")
    assert found is not None
    assert found.group(0) == marker


@pytest.mark.parametrize(
    "text",
    [
        "[1]",
        "(see below)",
        "https://example.test/Book?name=Alex&ref=1",
        "<https://example.test/path>",
        "[details](https://example.test/a%20b)",
        "Hello Jane Example,",
    ],
)
def test_ordinary_text_and_links_are_allowed(text: str) -> None:
    assert chain_text.UNFILLED.search(text) is None


@pytest.mark.parametrize("label", ["Site", "Name", "Company"])
def test_link_label_and_standalone_placeholder(label: str) -> None:
    marker = f"[{label}]"
    link = f"{marker}(https://example.test/Book?ref=1)"
    assert chain_text.UNFILLED.search(link) is None
    assert chain_text.UNFILLED.fullmatch(marker) is not None
    assert chain_text.UNFILLED.findall(f"See {link}, then {marker}.") == [marker]


def test_link_does_not_hide_unfilled_values() -> None:
    assert chain_text.UNFILLED.findall("[Site](https://example.test/{name})") == ["{name}"]
    assert chain_text.UNFILLED.findall("[Site](https://example.test") == ["[Site]"]
    assert chain_text.UNFILLED.findall("[Name](see below)") == ["[Name]"]
    assert chain_text.UNFILLED.findall("[Site](https://)") == ["[Site]"]


@pytest.mark.parametrize("field", ["subject", "body", "followup"])
async def test_queue_rejects_unfilled_before_storage(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, field: str
) -> None:
    if field == "subject":
        monkeypatch.setattr(w, "SUBJECT", "Question for [Name]")
    elif field == "body":
        monkeypatch.setattr(w, "FIRST_BODY", w.FIRST_BODY + " Hello YOUR_NAME.")
    else:
        monkeypatch.setitem(w.FOLLOW_BODY, 2, "[reminder] fixed\nHello %name%.")
    world = await w.world(session, monkeypatch)
    await w.lead(session, world.hypothesis_id, "lead@guard.example.test")
    report = await queue.build(
        session, w.CorridorRewriter(), hypothesis_id=world.hypothesis_id, limit=1
    )
    assert report.prepared == 0
    assert any("подстановка без значения" in reason for reason in report.waiting)
    assert await session.scalar(select(MessageModel.id)) is None


@pytest.fixture
async def queued(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> MessageModel:
    world = await w.world(session, monkeypatch)
    [message] = await _queued(session, world)
    return message


async def test_answer_rejected_during_assembly(
    session: AsyncSession,
    queued: MessageModel,
) -> None:
    assert queued.thread_id is not None
    with pytest.raises(NotReadyError, match="подстановка без значения"):
        await stages.answer_text(session, Stage.SALES, queued.thread_id, "Hi <name>.", "Ответ")


async def test_first_subject_rechecked_before_send(
    session: AsyncSession,
    queued: MessageModel,
) -> None:
    await stages.check_sales(session, queued)
    queued.subject = "Question for {name}"
    await session.flush()
    await session.refresh(queued)
    assert queued.subject == "Question for {name}"
    with pytest.raises(NotReadyError, match="в теме письма подстановка без значения"):
        await stages.check_sales(session, queued)


@pytest.mark.parametrize("step", [FIRST_STEP, FIRST_STEP + 1, ANSWER_STEP])
async def test_each_body_rechecked_before_send(
    session: AsyncSession, queued: MessageModel, step: int
) -> None:
    assert queued.body is not None
    if step == FIRST_STEP + 1:
        # Добивка наследует адрес первого письма, но получает ключ своего шага.
        dialog = await mail.linked(session, queued.thread_id)
        assert dialog is not None
        assert queued.idempotency_key == letter.key(dialog.host, dialog.lead.email, FIRST_STEP)
        queued.idempotency_key = letter.key(dialog.host, dialog.lead.email, step)
    queued.step = step
    await session.flush()
    await stages.check_sales(session, queued)
    queued.body = f"Hello [Name].\n{queued.body}"
    await session.flush()
    await session.refresh(queued)
    assert queued.step == step
    assert queued.body is not None
    assert queued.body.startswith("Hello [Name].\n")
    refusal = mail.FollowupStoppedError if step == FIRST_STEP + 1 else NotReadyError
    with pytest.raises(refusal, match="подстановка без значения"):
        await stages.check_sales(session, queued)
