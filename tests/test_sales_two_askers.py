"""№2679. Решение по вопросу одного автора сохраняет очередь другого автора."""

from __future__ import annotations

from datetime import timedelta

import pytest
from backend.api.sales.close import release_answered
from backend.features.agent import drafts
from backend.features.agent.settings import AgentSettingsRepository
from backend.features.core.domain import DraftStatus, MessageStatus, ReplyKind, Stage
from backend.features.core.models.access import UserModel
from backend.features.core.models.agent import AgentDraftModel
from backend.features.core.models.outreach import MessageModel, ReplyModel
from backend.features.letters.sending import Sending
from backend.features.outreach.threads import review_of
from backend.features.sales import close_manual
from backend.features.sales.agent import notify, parts
from backend.features.sales.reply_kind import KindFound, SalesKind
from backend.features.sales.reply_routes import Route
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession
from tests import test_sales_close_without_answer as manual
from tests import test_sales_draft_notify as notices
from tests import test_sales_send_world as w
from tests.test_sales_agent_stage import sales_on
from tests.test_sales_draft_decisions import _decisions
from tests.test_sales_draft_notify import alerts, pauses, wired
from tests.test_sales_later_reply_settles import _sales
from tests.test_sales_reply_routing import secret
from tests.test_sales_send import JANE, _seen
from tests.test_sales_switch import sales_switched_on
from tests.test_sales_thread_answer import TEXT, Answered, _answers, answered

__all__ = [
    "alerts",
    "answered",
    "pauses",
    "sales_on",
    "sales_switched_on",
    "secret",
    "wired",
]

pytestmark = pytest.mark.usefixtures("sales_switched_on", "sales_on", "secret")

COLLEAGUE = "office@acme.example.test"


async def _question(
    session: AsyncSession,
    first: MessageModel,
    sender: str,
    number: int,
) -> ReplyModel:
    text = "Can you describe the audit?" if sender == JANE else "When can we start?"
    reply = ReplyModel(
        thread_id=first.thread_id,
        message_id=first.id,
        kind=ReplyKind.HUMAN,
        raw_body=text,
        from_email=sender,
        subject=f"Re: {first.subject}",
        inbound_message_id=f"<ask-{number}@acme.example.test>",
        created_at=w.NOW + timedelta(hours=1, minutes=number),
    )
    session.add(reply)
    await session.flush()
    found = KindFound(SalesKind.QUESTION, 0.95, quote=text)
    handled = await _sales(session, found).handle(reply.id)
    await session.commit()
    await session.refresh(reply)
    assert (handled.route, handled.waits) == (Route.AGENT.value, True)
    assert review_of(reply, Stage.SALES).waiting
    return reply


async def _draft(session: AsyncSession, reply: ReplyModel) -> AgentDraftModel:
    """Готовый черновик на конкретный вопрос, как в тесте ответа из переписки."""
    repository = AgentSettingsRepository(session)
    await repository.save(Stage.SALES, parts.DEFAULTS, author="тест")
    settings = await repository.current(Stage.SALES)
    assert settings is not None
    draft = AgentDraftModel(
        reply_id=reply.id,
        settings_id=settings.id,
        status=DraftStatus.DRAFTED,
        body=TEXT,
        model="made-up-model",
        prompt_version="made-up-prompt-v1",
    )
    session.add(draft)
    await session.commit()
    return draft


async def _visible(
    session: AsyncSession,
    client: AsyncClient,
    headers: dict[str, str],
    reply: ReplyModel,
) -> None:
    await session.refresh(reply)
    assert reply.thread_id is not None
    assert review_of(reply, Stage.SALES).waiting
    assert (reply.reviewed_by, reply.reviewed_at) == (None, None)
    assert await manual._state(client, reply.thread_id, headers) == "sales_pending"
    work = await client.get("/api/overview/work", headers=headers)
    assert work.status_code == 200, work.text
    assert work.json()["sales_threads"] == 1


async def test_close_only_releases_the_selected_authors_questions(
    session: AsyncSession,
    answered: Answered,
    client: AsyncClient,
    make_user: manual.MakeUser,
    sign_in: manual.SignIn,
) -> None:
    old = answered.reply
    old.from_email = f"  {JANE.upper()}  "
    await session.flush()
    other = await _question(session, answered.first, COLLEAGUE, 2)
    current = await _question(session, answered.first, JANE, 3)
    before = dict(other.model_parse or {})
    headers = await manual._admin(make_user, sign_in)
    assert current.thread_id is not None
    path = manual._close(current.thread_id)
    body = {"reply_id": current.id}
    closed = await client.post(path, headers=headers, json=body)
    assert closed.status_code == 200, closed.text
    assert closed.json()["released"] == [old.id, current.id]
    assert closed.json()["later"] == 0
    assert "ещё ждут человека" in closed.json()["said"]
    for reply in (old, current):
        await session.refresh(reply)
        assert reply.reviewed_by == manual.ADMIN
        assert not review_of(reply, Stage.SALES).waiting
    at = current.reviewed_at
    assert at is not None
    again = await client.post(path, headers=headers, json=body)
    assert again.status_code == 409
    await session.refresh(current)
    assert current.reviewed_at == at
    await _visible(session, client, headers, other)
    assert other.model_parse == before
    assert await _answers(session, current.id) == 0
    assert await _answers(session, other.id) == 0
    assert len(_seen(answered.source)) == 1
    last = await client.post(path, headers=headers, json={"reply_id": other.id})
    assert last.status_code == 200, last.text
    assert last.json()["released"] == [other.id]
    assert await manual._state(client, current.thread_id, headers) == "replied"


@pytest.mark.usefixtures("wired")
async def test_repeated_notice_and_decision_send_one_answer_and_keep_other_question(
    session: AsyncSession,
    answered: Answered,
    client: AsyncClient,
    make_user: manual.MakeUser,
    sign_in: manual.SignIn,
    monkeypatch: pytest.MonkeyPatch,
    alerts: list[str],
) -> None:
    other = await _question(session, answered.first, COLLEAGUE, 2)
    current = await _question(session, answered.first, JANE, 3)
    assert current.thread_id is not None
    before = dict(other.model_parse or {})
    draft = await _draft(session, current)
    headers = await manual._admin(make_user, sign_in)
    api = notices.plug(monkeypatch, notices.BotApi(notices.ok()))
    first = await notify.run_notice(draft.id)
    again = await notify.run_notice(draft.id)
    assert first["status"] == "sent"
    assert again["skipped"] == "об этой версии черновика группе уже сообщено"
    [notice] = await notices.journal(session)
    assert notice.draft_id == draft.id
    assert notices.thread_of(notice.text) == str(current.thread_id)
    assert len(api.seen) == 1
    assert alerts == []
    assert await _decisions(session) == []
    by = drafts.Decider(name=manual.ADMIN)
    sending = Sending(session, answered.source, now=w.NOW + timedelta(hours=2))
    sent = await drafts.send_draft(session, sending, draft.id, body=None, by=by)
    await session.commit()
    await release_answered(session, current.thread_id, current.id, UserModel(email=by.name))
    with pytest.raises(drafts.DraftDecisionError, match="уже решили"):
        await drafts.send_draft(session, sending, draft.id, body=None, by=by)
    with pytest.raises(drafts.DraftDecisionError, match="уже решили"):
        await drafts.reject_draft(session, draft.id, reason="не тот язык", by=by)
    await session.refresh(draft)
    assert draft.status is DraftStatus.SENT
    assert draft.sent_message_id == sent.message_id
    [decision] = await _decisions(session)
    assert (decision["ответ"], decision["письмо"]) == (current.id, sent.message_id)
    [_, outgoing] = _seen(answered.source)
    assert (outgoing.to, outgoing.in_reply_to) == (JANE, current.inbound_message_id)
    assert await _answers(session, current.id) == 1
    assert await _answers(session, other.id) == 0
    letter = await session.get(MessageModel, sent.message_id)
    assert letter is not None
    assert (letter.status, letter.answers_reply_id) == (MessageStatus.SENT, current.id)
    for reply in (answered.reply, current):
        await session.refresh(reply)
        assert reply.reviewed_by == by.name
        assert not review_of(reply, Stage.SALES).waiting
    await _visible(session, client, headers, other)
    assert other.model_parse == before
    assert (await notify.run_notice(draft.id))["skipped"]
    assert len(api.seen) == 1


async def test_unknown_senders_are_not_grouped(
    session: AsyncSession,
    answered: Answered,
) -> None:
    old = answered.reply
    old.from_email = ""
    current = await _question(session, answered.first, JANE, 2)
    current.from_email = "  "
    await session.commit()
    assert current.thread_id is not None
    done = await close_manual.close(
        session,
        current.thread_id,
        reply_id=current.id,
        by=manual.ADMIN,
    )
    assert done.released == (current.id,)
    await session.refresh(old)
    assert review_of(old, Stage.SALES).waiting


async def test_auto_reply_does_not_choose_between_two_authors(
    session: AsyncSession,
    answered: Answered,
) -> None:
    other = await _question(session, answered.first, COLLEAGUE, 2)
    robot = await _question(session, answered.first, JANE, 3)
    robot.kind = ReplyKind.AUTO_REPLY
    await session.commit()
    assert robot.thread_id is not None
    with pytest.raises(close_manual.CloseRefusedError, match="другие вопросы"):
        await close_manual.close(
            session,
            robot.thread_id,
            reply_id=robot.id,
            by=manual.ADMIN,
        )
    for reply in (answered.reply, other):
        await session.refresh(reply)
        assert review_of(reply, Stage.SALES).waiting
