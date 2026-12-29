"""Окончательное решение по ответу снимает ожидание с ранних ответов того же диалога.

Неясный ответ лида ждёт человека, а следующий ответ того же диалога решается без него —
отсылкой к коллеге (новый лид, диалог закрыт) или иначе; первый ответ тогда висел бы в
«ждёт человека». Решение по более позднему ответу — диалог закрыт, отсылка к коллеге, отписка,
передача телемаркетологу — отвечает и на ранние: они перестают ждать словами «решён следующим
ответом №N: <вид>» (решение владельца 09.11).

При отказе «не интересно» или «не сейчас» снимаются только ответы самого отказавшегося.
Чужой вопрос остаётся в очереди даже после закрытия рассылки. Если адрес неизвестен,
совпадение авторов не установлено. Успешная передача охватывает весь диалог.

**Что снимается.** Ответы человека этого диалога с меньшим номером, которые ждут человека
(`threads.review_of`) и уже разобраны — в снимке есть вид. Неразобранный ответ (отказ модели,
продажи были выключены) ждёт дальше: снимок без вида задача разбора возьмёт снова, и закрытый здесь
он бы снова открылся. Поля решения человека (`reviewed_*`) не трогаются: решал сервис, а не
человек. Не коммитит: снимки ложатся тем же коммитом, что и решение по позднему ответу.
"""

from __future__ import annotations

import logging

from sqlalchemy import Select, false, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.features.core.domain import Stage
from backend.features.core.models.outreach import ReplyModel
from backend.features.outreach.threads import review_of
from backend.features.sales.reply_kind import SalesKind
from backend.features.sales.reply_routes import KIND_WORDS, Decision, Route

logger = logging.getLogger(__name__)

#: Чем ранний ответ снят с ожидания — словами; дальше — номер позднего ответа и его вид.
LATER = "решён следующим ответом"


async def settle_decision(
    session: AsyncSession, reply: ReplyModel, kind: SalesKind, decision: Decision
) -> None:
    """Отказ снимает ожидание только у своего автора. Передача решается отдельно."""
    if not decision.waits:
        await settle_earlier(
            session,
            reply,
            KIND_WORDS[kind],
            same_sender_only=decision.route is Route.CLOSED,
        )


def _earlier(reply: ReplyModel, *, same_sender_only: bool) -> Select[tuple[ReplyModel]]:
    """При отказе сравниваем адреса входящих писем, включая ответы с другого ящика."""
    query = (
        select(ReplyModel)
        .where(ReplyModel.thread_id == reply.thread_id, ReplyModel.id < reply.id)
        .order_by(ReplyModel.id)
    )
    if not same_sender_only:
        return query
    sender = (reply.from_email or "").strip().lower()
    if not sender:
        return query.where(false())
    return query.where(func.lower(func.trim(ReplyModel.from_email)) == sender)


async def settle_earlier(
    session: AsyncSession, reply: ReplyModel, words: str, *, same_sender_only: bool = False
) -> tuple[int, ...]:
    """Снять ожидание с ранних разобранных ответов в пределах принятого решения."""
    if reply.thread_id is None:
        return ()
    earlier = (await session.scalars(_earlier(reply, same_sender_only=same_sender_only))).all()
    said = f"{LATER} №{reply.id}: {words}"
    settled = tuple(one.id for one in earlier if _settle(one, said))
    if settled:
        logger.info(
            "продажи: ранние ответы диалога решены следующим",
            extra={"reply": reply.id, "thread_id": reply.thread_id, "settled": settled},
        )
    return settled


def _settle(reply: ReplyModel, said: str) -> bool:
    snapshot = reply.model_parse or {}
    if not snapshot.get("kind") or not review_of(reply, Stage.SALES).waiting:
        return False
    reply.model_parse = {**snapshot, "waits": False, "reason": said}
    return True
