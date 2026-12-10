"""«В отказ» — решение человека по лиду рекламодателя, который ждёт человека.

Слово владельца 25.11.2026: ответ рекламодателя «спасибо, нам это не интересно» висел
в «Диалогах с рекламодателями» как «лид — ждёт человека», а снять его можно было только «Взять в
работу» — и лид уходил в CRM. Отказ снимает ответ с ожидания теми же `reviewed_by`/`reviewed_at`, что
«взять» (по ним «ждёт человека» считают все этапы), и ставит `decision = refused`: так переписка
показывает «лид в отказе», а передача в CRM и выгрузка лидов его не берут (`lead_handoff._leads`).

Проверки — те же, что у «взять» (`ReplyRepository.open_lead`): не лид, уже в работе или уже в
отказе — отказ словами до записи. Журнал пишет маршрут (`AuditAction.LEAD_REFUSED`).

**Решение по ответу закрывает и ранние ждущие ответы того же диалога** (`cover_earlier`,
01.12.2026): у собеседника, писавшего не раз, «В отказ» по последнему ответу оставлял
ранние ждать человека, и диалог оставался «лид — ждёт человека». Решают переписку, а не письмо:
ранние получают то же решение, тот же «кто и когда». Ответ, пришедший позже решения, ждёт, как и ждал.

**Решение человека снимает метки модели** (`lift_model_marks`, 02.12.2026). Модель ставит те же
поля решения, что кнопки, — отказом по виду ответа и парковкой лида, которому пишет система
(`lead_decision.py`). Человек сильнее: «Взять в работу» и «В отказ» сначала снимают парковку со всего
диалога, «Взять в работу» по отказу модели — и его.
"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import ColumnElement, and_, update
from sqlalchemy.ext.asyncio import AsyncSession

from backend.features.core.domain import ReplyDecision, ReplyKind
from backend.features.core.models.outreach import ReplyModel
from backend.features.replies.lead_decision import MODEL_BY, parked
from backend.features.replies.repository import ReplyRepository

#: `MODEL_BY` живёт в `lead_decision.py` (его читает и репозиторий); имя — и отсюда, как до переезда.
__all__ = ["MODEL_BY", "cover_earlier", "lift_model_marks", "refuse", "waiting_before"]


async def refuse(
    repository: ReplyRepository, reply: ReplyModel, *, by: str, now: datetime | None = None
) -> datetime:
    """Лид — в отказ: кто и когда, и слово решения. Возвращает время решения."""
    await repository.open_lead(reply)
    moment = now or datetime.now(UTC)
    reply.reviewed_by = by[:128]
    reply.reviewed_at = moment
    reply.decision = ReplyDecision.REFUSED
    return moment


def waiting_before(reply: ReplyModel) -> ColumnElement[bool]:
    """Ранние ждущие ответы человека того же диалога, что `reply`. Их закрывает решение по `reply`
    (`cover_earlier`), а письмо лиду без человека они держат: метка письма накрыла бы ранний вопрос
    на срок письма (`lead_park.earlier_waiting`). Одно условие на оба пути."""
    return and_(
        ReplyModel.thread_id == reply.thread_id,
        ReplyModel.id != reply.id,
        ReplyModel.kind == ReplyKind.HUMAN,
        ReplyModel.reviewed_at.is_(None),
        ReplyModel.created_at <= reply.created_at,
    )


async def cover_earlier(session: AsyncSession, reply: ReplyModel) -> int:
    """Ранние ждущие ответы человека того же диалога — тем же решением, что у `reply` (взят или в
    отказе): «кто и когда» и слово решения. Сколько закрыто. Передачу в CRM это не ставит: её
    ставит кнопка только по своему ответу, а в отказе ответ в CRM и не уходит."""
    if reply.thread_id is None or reply.reviewed_at is None:
        return 0
    covered = await session.execute(
        update(ReplyModel)
        .where(waiting_before(reply))
        .values(
            reviewed_by=reply.reviewed_by, reviewed_at=reply.reviewed_at, decision=reply.decision
        )
        .execution_options(synchronize_session=False)
    )
    return int(getattr(covered, "rowcount", 0) or 0)


async def lift_model_marks(session: AsyncSession, reply: ReplyModel, *, refusal: bool) -> int:
    """Снять метки модели с диалога ответа `reply` — по нему решает человек. Сколько снято.

    **Парковка снимается всегда** (`lead_decision.parked`): лид, которому пишет система, человек
    берёт в работу или отправляет в отказ — письмо системы его больше не ведёт. Снятые ответы снова
    ждут: ранние тут же получают решение человека (`cover_earlier`), поздний ждёт его, как любой
    ответ после решения.

    **Отказ модели — при `refusal` и только с ответа, на котором он стоит**, как с 01.12.2026:
    ошиблась модель — «Взять в работу» ставит решение человека, и отказ модели снимается со всего
    диалога. «В отказ» по лиду в отказе — отказ словами (`ReplyRepository.open_lead`): снимать его
    незачем. Отказ человека снимать нечем, как и прежде."""
    if reply.thread_id is None:
        return 0
    marks = parked()
    if refusal and reply.reviewed_by == MODEL_BY:
        marks = ReplyModel.reviewed_by == MODEL_BY  # все метки модели диалога: и отказ, и парковка
    lifted = await session.execute(
        update(ReplyModel)
        .where(ReplyModel.thread_id == reply.thread_id, marks)
        .values(reviewed_by=None, reviewed_at=None, decision=None)
        .execution_options(synchronize_session=False)
    )
    await session.refresh(reply)
    return int(getattr(lifted, "rowcount", 0) or 0)
