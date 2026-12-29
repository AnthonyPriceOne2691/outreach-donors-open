"""Сверка записей базы знаний перед отправкой ответа агента продаж.

Проверка до создания письма сохраняет возможность запросить новый черновик.
Последняя сверка всегда использует точный номер входящего письма.
"""

from __future__ import annotations

from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.features.core.domain import ReplyKind
from backend.features.core.models.agent import AgentDraftModel
from backend.features.core.models.outreach import MessageModel, ReplyModel
from backend.features.letters.chain import ANSWER_STEP
from backend.features.letters.sending import NotReadyError
from backend.features.sales import letter, sender
from backend.features.sales.models import SalesKbEntryModel


async def before_queue(
    session: AsyncSession,
    thread_id: int,
    text: str,
    signer: sender.Sender,
) -> None:
    """Мост подготовки знает только переписку. При нескольких ответах ждём точного номера."""
    replies = await session.scalars(
        select(ReplyModel.id)
        .where(ReplyModel.thread_id == thread_id, ReplyModel.kind == ReplyKind.HUMAN)
        .limit(2)
    )
    ids = replies.all()
    if len(ids) == 1:
        await _check_text(session, ids[0], text, signer)


async def check(session: AsyncSession, message: MessageModel, signer: sender.Sender) -> None:
    """Проверяем подписанный текст непосредственно перед отправкой, включая повторные попытки."""
    if message.step < ANSWER_STEP or message.answers_reply_id is None:
        return
    await _check_text(session, message.answers_reply_id, message.body or "", signer)


async def _check_text(
    session: AsyncSession,
    reply_id: int,
    text: str,
    signer: sender.Sender,
) -> None:
    draft = await session.scalar(
        select(AgentDraftModel)
        .where(AgentDraftModel.reply_id == reply_id)
        .execution_options(populate_existing=True)
    )
    if draft is None or not draft.body.strip():
        return
    ids = draft.meta.get("kb_ids")
    if ids and letter.answered(draft.body.strip(), signer) == text:
        await _check_entries(session, draft, ids)


async def _check_entries(
    session: AsyncSession,
    draft: AgentDraftModel,
    ids: Sequence[int],
) -> None:
    """Повторная генерация переписывает черновик, поэтому сравниваем время обновления."""
    rows = await session.execute(
        select(
            SalesKbEntryModel.id,
            SalesKbEntryModel.title,
            SalesKbEntryModel.active,
            SalesKbEntryModel.updated_at,
        ).where(SalesKbEntryModel.id.in_(ids))
    )
    current = {row.id: row for row in rows}
    titles = draft.meta.get("kb_titles", {})
    for entry_id in ids:
        entry = current.get(entry_id)
        if entry is not None and entry.active and entry.updated_at <= draft.updated_at:
            continue
        title = entry.title if entry is not None else titles.get(str(entry_id), f"№{entry_id}")
        raise NotReadyError(
            f"Запись «{title}» изменена после черновика, поправьте ответ или запросите новый"
        )
