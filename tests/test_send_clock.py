"""Окно получателя может закрыться за время ожидания DNS."""

from __future__ import annotations

from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest
from backend.config import sales as sales_cfg
from backend.features.contacts.mx import MailRoute
from backend.features.core.domain import MessageStatus, SenderStatus
from backend.features.core.models.outreach import MessageModel
from backend.features.letters import answers, recipient_dns
from backend.features.letters.sending import OutsideWindowError, Sending
from backend.features.outreach.repository import OutreachRepository
from sqlalchemy.ext.asyncio import AsyncSession
from tests import test_sales_send_world as w
from tests.test_recipient_dns_hold import Postman
from tests.test_sales_send import JANE
from tests.test_sales_send_zones import _letters, world
from tests.test_sales_thread_answer import TEXT, Answered, answered

__all__ = ["answered", "world"]

BERLIN = ZoneInfo("Europe/Berlin")
CLOSE = datetime(2026, 10, 14, 17, tzinfo=BERLIN).astimezone(UTC)


class Clock:
    """Время меняется при ответе DNS без ожидания по настоящим часам."""

    def __init__(self, before: datetime, after: datetime) -> None:
        self.now = before
        self.after = after
        self.asked: list[str] = []

    def moment(self) -> datetime:
        return self.now

    async def route(self, host: str, *, dns_timeout_sec: float | None = None) -> MailRoute:
        self.asked.append(host)
        self.now = self.after
        return MailRoute.MX


async def test_window_closes_while_dns_answers(
    session: AsyncSession, world: w.World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """В Берлине до DNS 16:59:59, после ответа 17:00:01. Захвата и расхода нет."""
    [letter] = await _letters(session, world, timezone=BERLIN.key)
    clock = Clock(CLOSE - timedelta(seconds=1), CLOSE + timedelta(seconds=1))
    postman = Postman()
    sending = Sending(session, postman)
    monkeypatch.setattr(sending, "_moment", clock.moment)
    monkeypatch.setattr(recipient_dns, "mail_route", clock.route)

    with pytest.raises(OutsideWindowError, match="вне окна получателя") as late:
        await sending.send(letter.id)

    assert clock.asked == [recipient_dns.domain_of(JANE)]
    assert late.value.delay is not None
    assert late.value.delay > timedelta(0)
    assert postman.sent == []
    await session.refresh(letter)
    assert letter.status is MessageStatus.QUEUED
    assert letter.sender_id is None
    assert letter.internet_message_id is None
    assert letter.sent_at is None
    await session.refresh(world.sales_box)
    assert world.sales_box.status is SenderStatus.FREE
    spent = await OutreachRepository(session).sent_today(now=clock.now, first_only=True)
    assert spent.get(world.sales_box.id, 0) == 0


async def test_dns_answers_before_closing_and_letter_goes(
    session: AsyncSession, world: w.World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """В 16:59:58 по часам получателя письмо ещё может уйти."""
    [letter] = await _letters(session, world, timezone=BERLIN.key)
    clock = Clock(CLOSE - timedelta(seconds=4), CLOSE - timedelta(seconds=2))
    postman = Postman()
    sending = Sending(session, postman)
    monkeypatch.setattr(sending, "_moment", clock.moment)
    monkeypatch.setattr(recipient_dns, "mail_route", clock.route)

    await sending.send(letter.id)

    assert clock.asked == [recipient_dns.domain_of(JANE)]
    assert postman.sent == [JANE]
    await session.refresh(letter)
    assert letter.status is MessageStatus.SENT
    assert letter.sender_id == world.sales_box.id
    assert letter.sent_at == clock.after


async def test_thread_answer_goes_after_closing_without_dns(
    session: AsyncSession, answered: Answered, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ответ в начатой переписке уходит и за границей рабочего окна."""
    monkeypatch.setattr(sales_cfg, "SEND_OPENS", time(9))
    monkeypatch.setattr(sales_cfg, "SEND_CLOSES", time(17))
    clock = Clock(CLOSE + timedelta(hours=2), CLOSE + timedelta(hours=3))
    monkeypatch.setattr(recipient_dns, "mail_route", clock.route)
    postman = Postman()

    thread_id = answered.first.thread_id
    assert thread_id is not None
    outcome = await answers.answer_reply(
        session,
        Sending(session, postman, now=clock.now),
        thread_id=thread_id,
        reply_id=answered.reply.id,
        body=TEXT,
        author_id=None,
    )

    assert clock.asked == []
    assert len(postman.sent) == 1
    saved = await session.get(MessageModel, outcome.message_id)
    assert saved is not None
    assert saved.status is MessageStatus.SENT
    assert saved.thread_id == thread_id
