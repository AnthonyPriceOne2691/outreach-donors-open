"""Письмо в переписке, которое уходит без человека: один путь отправки (02.12.2026).

Первое такое письмо — письмо на адрес из ответа (`redirect_send.py`, 16.11.2026); следующие письма
диалога рекламодателя, которые уходят сами, идут этим же путём. Письмо уходит без человека — значит,
так же, как первые письма очереди, которая уходит сама (`autosend.py`): окно получателя
(`autosend_window.in_window` — пояс по той же стране, что у первого письма рекламодателю), ящик
переписки и его лимиты (`limits.screen`: домен, направление, сниженный на сутки лимит; разгон —
`senders.pick`; пауза между первыми письмами ящика — `autosend.rests`), молчащий DNS получателя
(`recipient_dns.holds`). Отправка — та же (`Sending.send`) со всеми её проверками: стоп-лист,
решение по рекламодателю, подпись, ящик переписки. Своего механизма отправки нет: здесь только
«можно ли сейчас» и что вышло.

**Не сейчас — письмо ждёт, а не теряется.** Вне окна, ящик выбрал лимит или отдыхает, DNS молчит —
письмо остаётся в очереди переписки, причина — словами для строки решения (её показывает
«Диалоги»), следующий проход пробует снова. В общей очереди писем его нет: пачка и проход очереди
берут только первые письма (`LetterRepository.queued`), а с любого свободного ящика оно ушло бы
незнакомцем.

**Переписку ведёт человек — письмо снимается** с причиной (`held` у `attempt`): письмо поверх его
разговора спутало бы обоих. Занята ли переписка, решает правило своего письма (у переадресации —
`lead_redirect.held`) — в ту же минуту, перед попыткой.

**Ветка — выбор письма** (`in_reply_to` у `attempt`): `Message-ID` письма собеседника, под которым
наше ляжет у него в ящике, как наш ответ (`answers.py`); пусто — письмо без ветки.

Проход берёт строки решений по одной (`each_row`): сбой одной строки — откат её сессии и строка
журнала, проход идёт дальше; строка, на которой упало решение, ждёт паузу своего прохода
(`mark_tried`), а не каждого прохода.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Iterable
from datetime import datetime
from typing import Protocol

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import outreach as outreach_cfg
from backend.features.core.domain import MessageStatus, Stage
from backend.features.core.models.outreach import MessageModel, SenderModel
from backend.features.letters import autosend, autosend_window, mailbox, recipient_dns, settle
from backend.features.letters.answers import AnswerRefusedError, thread_sender
from backend.features.letters.chain import kind_of
from backend.features.letters.repository import LetterRepository
from backend.features.letters.sending import SendError, Sending, SuppressedError
from backend.features.outreach import health, limits
from backend.features.outreach import senders as sender_rules
from backend.features.outreach.repository import OutreachRepository

logger = logging.getLogger(__name__)

#: Письма без человека в переписке — у рекламодателей: их ящики, лимиты и паузы.
STAGE = Stage.ADVERTISERS

#: Чем кончилась попытка отправки — словами журнала и команды.
SENT = "ушло"


class PassRow(Protocol):
    """Строка прохода — решение по одной переписке (`lead_redirects`). Проход читает у неё только
    переписку; отметку попытки (`tried_at`) пишет запросом (`mark_tried`)."""

    @property
    def thread_id(self) -> int: ...


async def box_refusal(session: AsyncSession, box: SenderModel | None, now: datetime) -> str | None:
    """Почему ящик переписки сейчас не пишет первое письмо — словами; `None` — пишет.

    Те же правила, что у выбора ящика первого письма (`mailbox._free_box`), — только для одного
    ящика: ящик и его домен не на паузе, лимиты домена и направления, сниженный лимит, разгон
    и пауза между первыми письмами ящика у автоотправки. Ящики этапа читаются все: счёт домена
    и направления — по всем его ящикам, а не по одному."""
    silence = await mailbox.silence_of(session, box, gone="первого письма")
    if silence is not None or box is None:
        return silence or mailbox.SILENT
    sent = await OutreachRepository(session).sent_today(now=now, first_only=True)
    screened = limits.screen(
        (await session.scalars(select(SenderModel).order_by(SenderModel.id))).all(),
        stage=STAGE,
        sent_today=sent,
        domains=await limits.sending_domains(session),
        direction_limit=outreach_cfg.direction_limit(STAGE.value),
        now=now,
        cuts=await health.cuts(session, STAGE, now),
        direction_unread=outreach_cfg.direction_unread(STAGE.value),
    )
    fit = [one for one in screened.fit if one.id == box.id]
    if not fit:
        return screened.refused.get(box.id) or mailbox.SILENT
    if sender_rules.pick(fit, sent_today=sent, stage=STAGE, now=now) is None:
        return mailbox.spent_words(fit, now) or f"ящик {box.email} выбрал дневной лимит"
    rest = (await autosend.rests(session, STAGE, now)).get(box.id)
    if rest is not None:
        return f"ящик {box.email} отдыхает между первыми письмами — до {rest:%H:%M} UTC"
    return None


async def _not_now(session: AsyncSession, message: MessageModel, now: datetime) -> str | None:
    """Почему письмо не уходит в эту минуту — словами; `None` — уходит: окно получателя, ящик
    переписки и его лимиты, молчащий DNS домена получателя."""
    letter = await LetterRepository(session).letter(message.id)
    opened = await autosend_window.in_window(session, [letter], now)
    if message.id not in opened.ids:
        return opened.words
    box_id = await thread_sender(session, message.thread_id or 0)
    refusal = await box_refusal(session, await session.get(SenderModel, box_id), now)
    if refusal is not None:
        return refusal
    if letter.email and await recipient_dns.holds(letter.email, now=now):
        return f"DNS домена {recipient_dns.domain_of(letter.email)} не отвечает — письмо ждёт"
    return None


async def stop(session: AsyncSession, message: MessageModel, why: str) -> None:
    """Снять письмо из очереди с причиной — только если оно всё ещё там (`settle.leave`). Без
    фиксации. Им снимает и `attempt`, когда переписку ведёт человек, и тот, кто снимает своё
    письмо без попытки отправки (письма лиду при выключенном рубильнике)."""
    await settle.leave(
        session,
        message,
        was=MessageStatus.QUEUED,
        status=MessageStatus.STOPPED,
        failure_reason=why[:256],
        next_action_at=None,
    )


async def attempt(
    session: AsyncSession,
    sending: Sending,
    message: MessageModel,
    *,
    now: datetime,
    held: str | None,
    in_reply_to: str | None = None,
) -> str | None:
    """Отправить письмо переписки из очереди, если сейчас можно. `None` — ушло; иначе — почему нет,
    словами: ждёт (окно, ящик, DNS, отказ отправки, который пройдёт) или снято.

    `held` — почему письмо снимается, а не уходит: переписку ведёт человек; `None` — не снимается.
    `in_reply_to` — `Message-ID`, под которым письмо ляжет веткой (`Sending.send`). Снятие не
    фиксируется: вызывающий фиксирует его вместе со строкой решения (захват и «ушло» `Sending`
    фиксирует сам)."""
    if held is not None:
        await stop(session, message, held)
        return held
    try:
        waiting = await _not_now(session, message, now)
        if waiting is None:
            box_id = await thread_sender(session, message.thread_id or 0)
            await sending.send(message.id, from_sender_id=box_id, in_reply_to=in_reply_to)
    except (SuppressedError, AnswerRefusedError) as exc:
        # Стоп-лист после решения или ящик переписки удалили — ждать письму нечего.
        waiting = str(exc)
        logger.info("%s №%s снято — %s", kind_of(message.step), message.id, waiting)
        await stop(session, message, waiting)
    except SendError as exc:
        waiting = str(exc)
        logger.info("%s №%s ждёт — %s", kind_of(message.step), message.id, waiting)
    return waiting


async def mark_tried(
    session: AsyncSession, model: type[PassRow], row_id: int, now: datetime
) -> None:
    """Отметить попытку строки `row_id` после сбоя: откат снял и отметку, а без неё строка, на
    которой упало решение, бралась бы каждым проходом, а не после паузы. Не записалась отметка —
    строка журнала, проход идёт дальше."""
    try:
        await session.execute(update(model).filter_by(id=row_id).values(tried_at=now))
        await session.commit()
    except Exception:
        await session.rollback()
        logger.exception("отметка попытки строки №%s (%s) не записалась", row_id, model.__name__)


async def each_row[R: PassRow](
    session: AsyncSession,
    model: type[R],
    ids: Iterable[int],
    step: Callable[[R], Awaitable[str]],
    *,
    failed: str,
    tried: datetime | None = None,
) -> dict[int, str]:
    """Пройти строки `ids` по одной: `step` делает со строкой своё и говорит, что вышло. Итог —
    номер переписки → эти слова.

    Сбой строки — откат её сессии и строка журнала (`failed` — слова с номером строки); проход идёт
    дальше, строки после отката перечитываются (`session.get`). `tried` — и отметка попытки
    (`mark_tried`): строка ждёт паузу, а не следующего прохода."""
    done: dict[int, str] = {}
    for row_id in ids:
        row = await session.get(model, row_id)
        if row is None:
            continue
        thread = row.thread_id
        try:
            done[thread] = await step(row)
        except Exception:
            await session.rollback()
            logger.exception(failed, row_id)
            if tried is not None:
                await mark_tried(session, model, row_id, tried)
    return done
