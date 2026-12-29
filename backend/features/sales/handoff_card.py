"""Что известно о лиде и диалоге в момент передачи — карточка для примечания и сообщения.

Карточку собирает задача передачи (`handoff.process`) из базы: лид, гипотеза, сайт, последнее
письмо человека, сводка переписки числами и то, что о лиде сказал разбор ответов (v2): о чём его
проект и какие услуги ему интересны (`reply_kind.told`). Проект и услуги нужны телемаркетологу для
MQL (Ф5: в сводке — проект, услуги и ГЕО); их берут из снимков всех ответов диалога, а не
только последнего: «да, давайте созвонимся» об услугах не говорит, а прошлое письмо говорило.
Проект — последний названный; услуги — все названные, в порядке, как их назвали.

**Телефон — все номера для связи из ответов диалога** (`phones`, разбор v3): «да, звоните
завтра» номера не повторяет, а прошлое письмо его давало. Один номер в разных записях (те же
цифры) — один раз, в записи, где его дали впервые. Для подписи единственного номера
сверяем автора этой записи с отправителем последнего письма человека.

**Последнее письмо — ответ человека или его отписка словами** (`FORWARDED`): автоответ
телемаркетологу не нужен, а «больше не пишите» от лида, которому уже звонят, — нужно.

**Причина передачи — из снимка последнего письма** (`handoff_text.WHY_KEY`): её кладёт передача,
когда телемаркетологу нужно знать, зачем лид у него («задал вопрос, ссылок менеджера нет»).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Any, TypedDict

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.features.core.domain import ReplyKind, Stage
from backend.features.core.models.domain import DomainModel
from backend.features.core.models.outreach import MessageModel, ReplyModel
from backend.features.replies.quoting import written_by_hand
from backend.features.sales.handoff_text import WHY_KEY, Card, attributed_phones
from backend.features.sales.models import (
    SalesHandoffModel,
    SalesHypothesisModel,
    SalesLeadModel,
)
from backend.features.sales.reply_kind import phone_digits

#: Какие письма человека уходят телемаркетологу: ответ и отписка словами — не автоответ.
FORWARDED = (ReplyKind.HUMAN, ReplyKind.UNSUBSCRIBE)


async def latest_reply(session: AsyncSession, thread_id: int) -> ReplyModel | None:
    """Последнее письмо человека в диалоге (`FORWARDED`): по нему задача решает, есть ли что
    записать в Kommo и о чём сказать телемаркетологу."""
    found: ReplyModel | None = await session.scalar(
        select(ReplyModel)
        .where(ReplyModel.thread_id == thread_id, ReplyModel.kind.in_(FORWARDED))
        .order_by(ReplyModel.created_at.desc(), ReplyModel.id.desc())
        .limit(1)
    )
    return found


class _ReplyFields(TypedDict):
    """Поля карточки, которые определяет последнее письмо человека."""

    reply_id: int | None
    reply_at: datetime | None
    reply_subject: str
    reply_text: str
    reply_from: str
    why: str


def _text(value: str | None) -> str:
    """В карточке отсутствующее текстовое поле остаётся пустой строкой."""
    return value or ""


def _reply_fields(reply: ReplyModel | None) -> _ReplyFields:
    """При ручной передаче без ответа дата и номер письма отсутствуют."""
    if reply is None:
        return _ReplyFields(
            reply_id=None, reply_at=None, reply_subject="", reply_text="", reply_from="", why=""
        )
    return _ReplyFields(
        reply_id=reply.id,
        reply_at=reply.created_at,
        reply_subject=_text(reply.subject),
        reply_text=written_by_hand(reply.raw_body),
        reply_from=_text(reply.from_email),
        why=_why(reply),
    )


async def _counts(session: AsyncSession, thread_id: int) -> tuple[int, int, datetime | None]:
    """Число отправленных писем, число ответов человека и время первой отправки."""
    sent, first = (
        await session.execute(
            select(func.count(), func.min(MessageModel.sent_at)).where(
                MessageModel.thread_id == thread_id, MessageModel.sent_at.is_not(None)
            )
        )
    ).one()
    replies = await session.scalar(
        select(func.count())
        .select_from(ReplyModel)
        .where(ReplyModel.thread_id == thread_id, ReplyModel.kind == ReplyKind.HUMAN)
    )
    return int(sent), int(replies or 0), first


async def card_of(session: AsyncSession, row: SalesHandoffModel) -> Card:
    """Что известно о лиде и диалоге: лид, гипотеза, сайт, последний ответ, сводка, проект,
    услуги и номера для связи."""
    found = await session.execute(
        select(SalesLeadModel, SalesHypothesisModel.name, DomainModel.host)
        .join(SalesHypothesisModel, SalesHypothesisModel.id == SalesLeadModel.hypothesis_id)
        .join(DomainModel, DomainModel.id == SalesLeadModel.domain_id)
        .where(SalesLeadModel.id == row.lead_id)
        .execution_options(populate_existing=True)
    )
    lead, hypothesis, host = found.one()._tuple()
    reply = await latest_reply(session, row.thread_id)
    sent, replies, first = await _counts(session, row.thread_id)
    parsed = await session.execute(
        select(ReplyModel.model_parse, ReplyModel.from_email)
        .where(ReplyModel.thread_id == row.thread_id, ReplyModel.model_parse.is_not(None))
        .order_by(ReplyModel.created_at, ReplyModel.id)
    )
    answers = parsed.tuples().all()
    project, services = told(snap for snap, _ in answers)
    fields = _reply_fields(reply)
    return Card(
        thread_id=row.thread_id,
        lead_id=lead.id,
        email=lead.email,
        name=_text(lead.name),
        company=_text(lead.company),
        site=host,
        hypothesis=hypothesis,
        country=_text(lead.country),
        language=_text(lead.language),
        sent=sent,
        replies=replies,
        first_sent_at=first,
        project=project,
        services=services,
        phones=_phones_by_sender(answers, reply_from=fields["reply_from"]),
        **fields,
    )


def _why(reply: ReplyModel | None) -> str:
    """Причина передачи из снимка последнего письма; нет — пусто."""
    snapshot = reply.model_parse if reply is not None else None
    found = snapshot.get(WHY_KEY) if isinstance(snapshot, dict) else None
    return found.strip() if isinstance(found, str) else ""


def told(snapshots: Iterable[Mapping[str, Any] | None]) -> tuple[str, tuple[str, ...]]:
    """Проект и услуги из снимков разбора ответов продаж по порядку: проект — последний
    названный, услуги — все, без повторов. Снимки других этапов и записки без вида не в счёт."""
    project = ""
    services: dict[str, None] = {}
    for snap in snapshots:
        if not snap or snap.get("stage") != Stage.SALES.value:
            continue
        named = snap.get("project")
        if isinstance(named, str) and named.strip():
            project = named.strip()
        listed = snap.get("services")
        for title in listed if isinstance(listed, list) else []:
            if isinstance(title, str) and title.strip():
                services.setdefault(title.strip(), None)
    return project, tuple(services)


def _phones_by_sender(
    answers: Iterable[tuple[Mapping[str, Any] | None, str | None]],
    *,
    reply_from: str,
) -> tuple[str, ...]:
    """У каждого номера сохраняем адрес автора первого ответа с этим номером."""
    found: dict[str, tuple[str, str]] = {}
    for snapshot, sender in answers:
        for phone in phones((snapshot,)):
            found.setdefault(phone_digits(phone), (phone, (sender or "").strip()))
    return attributed_phones(tuple(found.values()), reply_from=reply_from)


def phones(snapshots: Iterable[Mapping[str, Any] | None]) -> tuple[str, ...]:
    """Номера для связи из снимков разбора ответов продаж по порядку; тот же номер (те же цифры) —
    один раз. Снимки других этапов и записки без номеров не в счёт."""
    found: dict[str, str] = {}
    for snap in snapshots:
        if not snap or snap.get("stage") != Stage.SALES.value:
            continue
        listed = snap.get("phones")
        for phone in listed if isinstance(listed, list) else []:
            if isinstance(phone, str) and phone_digits(phone):
                found.setdefault(phone_digits(phone), phone.strip())
    return tuple(found.values())
