"""Диалоги: список и переписка целиком.

Смотреть переписку может каждый, у кого есть доступ к базе: цена,
полученная в письме, — это то же содержимое базы, что и метрики донора.
Ответ в переписке — письмо наружу, и право у него то же, что у отправки
письма из очереди (`send`). Черновик агента — под тем же правом: его пишут,
чтобы отправить, и он стоит денег модели. Файлы к ответу — своим модулем
(`files.py`), под теми же правами.

**Переписка продаж — ещё и с правом «Продажи»** (решение Anthony 10.10.2026, П2):
без него её нет в списке, а карточка, ответ и черновик — 403 словами
(`api/stage_access.py`).

**Список сужается этапом и ответом** (`?stage=`, `?answered=`, 16.11.2026): «Ждём ответа»
на экране «Письма» берёт переписки своего этапа без ответа, и спрашивать ради них переписки
всех этапов — вместе с продажами — незачем. Этап без права на него — 403 словами, как
у очереди писем этого этапа.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.agent.schemas import DraftCard
from backend.api.deps import actor, db_session, needs
from backend.api.letters.schemas import SendResult
from backend.api.replies.lead_kommo_schemas import thread_lead_kommo
from backend.api.sales.close import release_answered
from backend.api.sales.handoff import thread_handoff
from backend.api.stage_access import THREADS, on_thread
from backend.api.threads.auto_letters import LeadLetterCard
from backend.api.threads.schemas import AnswerBody, RedirectCard, ThreadCard, ThreadView
from backend.features.access.permissions import require_stage, visible_stages
from backend.features.agent.drafting import (
    DraftRefusedError,
    UnknownDraftReplyError,
    announce,
    draft_answer,
)
from backend.features.agent.drafts import (
    Decider,
    agent_writes,
    drafts_of,
    reject_reasons,
    settle_sent,
)
from backend.features.agent.writer import AgentWriter
from backend.features.core.domain import Permission, Stage
from backend.features.core.models.access import UserModel
from backend.features.core.models.outreach import ReplyModel
from backend.features.letters.answers import answer_reply
from backend.features.letters.mailbox import thread_mail
from backend.features.letters.outgoing_store import OutgoingFiles
from backend.features.letters.recheck_answer import prior_price
from backend.features.letters.sending import Sending
from backend.features.letters.transport_factory import Transports, in_use
from backend.features.outreach.repository import OutreachRepository
from backend.features.replies import lead_letter_shown
from backend.features.replies.attachments import ReplyFiles
from backend.features.replies.redirect_shown import shown
from backend.shared.database.ids import storable

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/threads", tags=["диалоги"])

_viewer = Depends(needs(Permission.VIEW))
#: Переписка по номеру: у переписки продаж — ещё право «Продажи» (П2).
_thread_viewer = Depends(on_thread(Permission.VIEW))
_thread_sender = Depends(on_thread(Permission.SEND))


def _stages(user: UserModel, stage: Stage | None) -> frozenset[Stage]:
    """Этапы списка: названный — только он, и только с правом на него; без этапа — все видимые."""
    if stage is None:
        return visible_stages(actor(user))
    require_stage(actor(user), stage, THREADS)
    return frozenset({stage})


@router.get("", response_model=list[ThreadCard], summary="Список диалогов")
async def all_threads(
    stage: Stage | None = None,
    answered: bool | None = None,
    user: UserModel = _viewer,
    session: AsyncSession = Depends(db_session),
) -> list[ThreadCard]:
    """Диалоги этапов, которые видит учётка: без права «Продажи» — без переписок продаж.

    `stage` — только этого этапа; `answered` — только с ответом (`true`) или без него
    (`false`, «Ждём ответа» на экране «Письма»). Без них — весь список, как прежде."""
    rows = await OutreachRepository(session).threads(stages=_stages(user, stage))
    # Переадресация и письма лиду в диалогах рекламодателей — одним заходом на весь список.
    redirects = await shown(session)
    lead_letters = await lead_letter_shown.shown(session)
    return [
        ThreadCard.of(row, redirects.get(row.thread.id), lead_letters.get(row.thread.id))
        for row in rows
        if answered is None or row.summary.answered is answered
    ]


@router.get("/{thread_id}", response_model=ThreadView, summary="Переписка целиком")
async def one_thread(
    thread_id: int,
    _: UserModel = _thread_viewer,
    session: AsyncSession = Depends(db_session),
) -> ThreadView:
    detail = await OutreachRepository(session).thread(thread_id)
    # Вложения — одним запросом на всю переписку и без самих файлов:
    # карточке нужны имена и размеры, а не мегабайты прайсов.
    files = await ReplyFiles(session).listed(reply.id for reply in detail.replies)
    drafts = await drafts_of(session, (reply.id for reply in detail.replies))
    view = ThreadView.of(
        detail,
        files,
        await thread_mail(session, detail.messages),
        drafts=drafts,
        agent_writes=await agent_writes(session, detail.row.stage),
        agent_reasons=reject_reasons(detail.row.stage),
        # Файлы наших писем и ждущие ответа — так же, одним запросом и без тел.
        outgoing=await OutgoingFiles(session).of_thread(thread_id),
        # Прежняя цена донора — только если в переписке был перезапрос цены: «Цена та же».
        prior=await prior_price(session, thread_id),
    )
    # Переадресация в диалоге рекламодателя: что решено по ответу «пишите на …» (16.11.2026).
    view.card.redirect = RedirectCard.of((await shown(session, [thread_id])).get(thread_id))
    # Письмо лиду без человека: уточнили предложение или лид на таймере — и что с письмом (02.12.2026).
    lead_letter = (await lead_letter_shown.shown(session, [thread_id])).get(thread_id)
    view.card.lead_letter = LeadLetterCard.of(lead_letter)
    # Передача лида телемаркетологу и её состояние — только у переписки продаж.
    view.handoff = await thread_handoff(session, detail.row.stage, thread_id)
    # Лид рекламодателя в Kommo и состояние записи — только у переписки рекламодателя.
    view.lead_kommo = await thread_lead_kommo(session, detail.row.stage, thread_id)
    return view


@router.post("/{thread_id}/answer", response_model=SendResult, summary="Ответить в переписке")
async def answer(
    thread_id: int,
    body: AnswerBody,
    author: UserModel = _thread_sender,
    session: AsyncSession = Depends(db_session),
) -> SendResult:
    """Наш ответ на ответ собеседника — и отправка сразу, тем ящиком, что начал
    переписку, на адрес, с которого ответили, веткой к его письму.

    Право — то же, что у отправки письма из очереди: это письмо наружу.
    """
    async with in_use(Transports()) as transports:
        outcome = await answer_reply(
            session,
            Sending(session, transports),
            thread_id=thread_id,
            reply_id=body.reply_id,
            body=body.body,
            author_id=author.id,
            file_ids=body.file_ids,
        )
    # Ответ ушёл мимо кнопки черновика — черновик к нему всё равно закрыт:
    # иначе он висел бы «ждёт человека» над уже отвеченным письмом. Письмо к
    # этому месту уже ушло и записано (`answer_reply`), поэтому сбой закрытия
    # черновика не превращает ответ в «не отправили»: черновик остаётся ждать
    # человека, причина — в журнале.
    try:
        async with session.begin_nested():
            await settle_sent(
                session,
                body.reply_id,
                message_id=outcome.message_id,
                text=body.body,
                by=Decider.of(author),
            )
        await session.commit()
    except Exception as exc:
        # Письмо ушло — сбой черновика его не отменяет. Точка сохранения уже
        # откатила своё; сессию закроет зависимость.
        logger.warning(
            "ответ в переписке №%s ушёл (письмо №%s), а черновик к нему не закрыт",
            thread_id,
            outcome.message_id,
            exc_info=exc,
        )
    # Ответ продаж, на который человек ответил, больше не ждёт человека — своей точкой
    # сохранения: сбой снятия письма не отменяет (`api/sales/close.py`). Не продаж — ничего.
    await release_answered(session, thread_id, body.reply_id, author)
    return SendResult(id=outcome.message_id, sender_email=outcome.sender_email, real=outcome.real)


@router.post(
    "/{thread_id}/replies/{reply_id}/draft",
    response_model=DraftCard,
    summary="Черновик агента — написать заново",
)
async def redraft(
    thread_id: int,
    reply_id: int,
    force: bool = False,
    _: UserModel = _thread_sender,
    session: AsyncSession = Depends(db_session),
) -> DraftCard:
    """Агент пишет черновик ответа сейчас, переписывая прежний нерешённый.

    Сразу, а не задачей: человек нажал и ждёт текст. Задача очереди пишет
    черновик сама после разбора ответа — кнопка нужна, когда тот не устроил
    или его ещё нет. `force` — «всё же написать», когда бриф этапа решил,
    что отвечать не нужно: решение брифа остаётся в `meta`.
    """
    # Номер больше столбца — «нет ответа», а не пятисотка (аудит 10.10.2026).
    reply = await session.get(ReplyModel, reply_id) if storable(reply_id) else None
    if reply is None or reply.thread_id != thread_id:
        raise UnknownDraftReplyError(
            f"В переписке №{thread_id} нет ответа №{reply_id} — черновик писать не к чему"
        )
    writer = AgentWriter()
    try:
        outcome = await draft_answer(session, writer, reply_id, again=True, force=force)
    finally:
        await writer.aclose()
    if outcome.skipped is not None:
        raise DraftRefusedError(f"Черновик не написан: {outcome.skipped}")
    await session.commit()
    await announce(outcome)
    [shown] = await drafts_of(session, [reply_id])
    return DraftCard.of(shown)
