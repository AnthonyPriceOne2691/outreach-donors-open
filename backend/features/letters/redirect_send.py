"""Письмо на адрес из ответа уходит само: в рабочие часы получателя и в лимитах ящика (16.11.2026).

Письмо уходит без человека — общим путём писем переписки, которые уходят сами (`thread_send.py`):
окно получателя, ящик переписки и его лимиты, пауза между первыми письмами ящика, молчащий DNS
получателя и та же отправка (`Sending.send`) со всеми её проверками. Не сейчас — письмо ждёт в
очереди переписки, причина — строкой решения (её показывает «Диалоги»), следующий проход пробует
снова. Здесь — только строки решений: какие ждут прохода и что с их письмом.

**Человек взял лид, пока письмо ждало, — письмо снимается** с причиной (`lead_redirect.held`):
лид ведёт он, и письмо новому адресату поверх его разговора спутало бы обоих.

Письмо уходит без ветки (`in_reply_to` пустой): это то же первое письмо, только новому адресату.

Проход (`run`): сначала решения по ответам, которые ждут (`redirect_letter.decide`), потом письма,
которые ждут отправки. Сбой одной строки — откат её сессии и строка журнала; проход идёт дальше
(`thread_send.each_row`).
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import Select, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.features.contacts.verifier import EmailVerifier
from backend.features.core.domain import MessageStatus
from backend.features.core.models.outreach import MessageModel
from backend.features.core.models.redirect import LeadRedirectModel
from backend.features.letters import thread_send
from backend.features.letters.redirect_letter import RETRY_AFTER, Asker, decide
from backend.features.letters.sending import Sending
from backend.features.letters.transport import Mail
from backend.features.replies.lead_redirect import State, held

#: Сколько строк проход берёт за раз — решений и писем отдельно. Ответов «пишите на …» в день
#: немного; потолок — чтобы сбой не держал проход минутами.
PASS_LIMIT = 10


async def deliver(
    session: AsyncSession, sending: Sending, row: LeadRedirectModel, *, now: datetime
) -> str:
    """Отправить письмо строки, если сейчас можно (`thread_send.attempt`). С фиксацией. Возвращает,
    что вышло, словами."""
    message = await session.get(MessageModel, row.message_id) if row.message_id else None
    if message is None or message.status is not MessageStatus.QUEUED:
        return "письма в очереди нет"
    row.tried_at = now
    taken = await held(session, row.thread_id, letting=message.id)
    waiting = await thread_send.attempt(session, sending, message, now=now, held=taken)
    row.reason = waiting
    await session.commit()
    return thread_send.SENT if waiting is None else waiting


def _due_pending(now: datetime) -> Select[tuple[LeadRedirectModel]]:
    """Решения, которые ждут прохода: ещё не брались или брались раньше `RETRY_AFTER`."""
    return select(LeadRedirectModel).where(
        LeadRedirectModel.state == State.PENDING,
        or_(LeadRedirectModel.tried_at.is_(None), LeadRedirectModel.tried_at <= now - RETRY_AFTER),
    )


def _queued_letters() -> Select[tuple[LeadRedirectModel]]:
    """Решения с письмом, которое ждёт в очереди."""
    return (
        select(LeadRedirectModel)
        .join(MessageModel, MessageModel.id == LeadRedirectModel.message_id)
        .where(LeadRedirectModel.state == State.LETTER, MessageModel.status == MessageStatus.QUEUED)
    )


@dataclass(slots=True)
class Passed:
    """Итог прохода — для журнала и команды: номер переписки → что вышло словами."""

    decided: dict[int, str] = field(default_factory=dict)
    delivered: dict[int, str] = field(default_factory=dict)

    @property
    def anything(self) -> bool:
        return bool(self.decided or self.delivered)


async def _ids(
    session: AsyncSession,
    statement: Select[tuple[LeadRedirectModel]],
    thread_ids: Collection[int] | None,
) -> list[int]:
    if thread_ids is not None:
        statement = statement.where(LeadRedirectModel.thread_id.in_(list(thread_ids)))
    rows = await session.scalars(statement.order_by(LeadRedirectModel.id).limit(PASS_LIMIT))
    return [row.id for row in rows.all()]


async def run(
    session: AsyncSession,
    asker: Asker,
    transports: Mail,
    *,
    now: datetime,
    thread_ids: Collection[int] | None = None,
    verifier: EmailVerifier | None = None,
) -> Passed:
    """Один проход: решения по ответам, которые ждут, потом письма, которые ждут отправки.
    `thread_ids` — только эти переписки (разовый проход командой); пусто — все."""

    async def decide_row(row: LeadRedirectModel) -> str:
        state = await decide(session, asker, row, now=now, verifier=verifier)
        return row.reason or state.value

    decided = await thread_send.each_row(
        session,
        LeadRedirectModel,
        await _ids(session, _due_pending(now), thread_ids),
        decide_row,
        failed="переадресация: решение по ответу строки №%s упало",
        tried=now,
    )
    sending = Sending(session, transports, now=now)
    delivered = await thread_send.each_row(
        session,
        LeadRedirectModel,
        await _ids(session, _queued_letters(), thread_ids),
        lambda row: deliver(session, sending, row, now=now),
        failed="переадресация: письмо строки №%s не отправилось",
    )
    return Passed(decided=decided, delivered=delivered)
