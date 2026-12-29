"""Первая причина ожидания письма продаж и следующий шаг. Только чтение.

Срок и возраст берём из resume_rows. Готовность означает отсутствие препятствий
на момент проверки. Срок добивки и рабочее окно учитывает план дня.
Цена сравнивается с тем же шагом набора переписки по сумме и валюте.
Версия цепочки меняется и при обычной правке текста, поэтому её не сравниваем.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.features.core import window
from backend.features.core.domain import Stage
from backend.features.core.models.domain import DomainModel
from backend.features.core.models.outreach import MessageModel
from backend.features.letters import mailbox
from backend.features.outreach import followup_caps, limits
from backend.features.sales import (
    accept_all,
    autobuild,
    bounced_elsewhere,
    chain,
    followup_texts,
    letter,
    letter_price,
    resume_rows,
    sender,
)
from backend.features.sales.clean_known import load_known
from backend.features.sales.cleaning import _stoplisted
from backend.features.sales.models import SalesLeadModel, SalesThreadModel
from backend.features.sales.policy import zones_of


class Reason(StrEnum):
    CLOSED = "лид закрыт или в стоп-листе"
    BOUNCED = "адрес отверг почту"
    CHECK = "адрес ждёт проверки"
    PRICE = "старая цена"
    SIGNATURE = "подпись или адрес отправителя устарели"
    REBUILD = "письмо требует пересборки"
    ZONE = "нет пояса получателя"
    BOX = "ящик отсутствует, выключен или на паузе"
    CAP = "дневной предел исчерпан"
    UNKNOWN = "неизвестно"
    MANUAL = "нужна ручная сверка"
    READY = "готово"


_ACTIONS = {
    Reason.CLOSED: "Не писать. Проверить статус лида и стоп-лист.",
    Reason.BOUNCED: "Проверить отказ доставки и уточнить адрес.",
    Reason.CHECK: "Проверить результат очистки адреса и ограничения гипотезы.",
    Reason.PRICE: "Сверить цену с текущим шагом цепочки и обновить текст.",
    Reason.SIGNATURE: "Проверить настройки отправителя и пересобрать письмо.",
    Reason.REBUILD: "Проверить данные лида и шаблон, пересобрать письмо.",
    Reason.ZONE: "Уточнить страну или часовой пояс лида.",
    Reason.BOX: "Проверить ящик и его домен на экране «Домены рассылки».",
    Reason.CAP: "Проверить доступный лимит в следующие сутки UTC.",
    Reason.UNKNOWN: "Вручную сверить недостающие данные перед возобновлением.",
    Reason.MANUAL: "Проверить исход добивки в переписке №{}. Не отправлять повторно.",
    Reason.READY: "Учитывать в плане на ближайшее допустимое окно отправки.",
}


@dataclass(frozen=True, slots=True)
class Decision:
    row: resume_rows.ResumeRow
    reason: Reason

    @property
    def next_step(self) -> str:
        action = _ACTIONS[self.reason]
        if self.reason is Reason.MANUAL:
            return action.format(self.row.manual_thread_id)
        return action


@dataclass(frozen=True, slots=True)
class _Facts:
    message: MessageModel
    lead: SalesLeadModel
    link: SalesThreadModel
    host: str


async def _facts(session: AsyncSession, ids: list[int]) -> dict[int, _Facts]:
    rows = await session.execute(
        select(MessageModel, SalesLeadModel, SalesThreadModel, DomainModel.host)
        .select_from(MessageModel)
        .join(SalesThreadModel, SalesThreadModel.thread_id == MessageModel.thread_id)
        .join(SalesLeadModel, SalesLeadModel.id == SalesThreadModel.lead_id)
        .join(DomainModel, DomainModel.id == SalesLeadModel.domain_id)
        .where(MessageModel.id.in_(ids))
    )
    return {msg.id: _Facts(msg, lead, link, host) for msg, lead, link, host in rows.tuples()}


def _address(lead: SalesLeadModel, shut: accept_all.Closed) -> Reason | None:
    """Общее правило автосборки и окна автоотправки действует только до первого письма."""
    why = accept_all.first_letter(lead, shut)
    if why is None:
        return None
    return Reason.BOUNCED if why == bounced_elsewhere.WORDS else Reason.CHECK


def _price_reason(matches: bool | None) -> Reason | None:
    """Неопределённая цена требует ручной сверки."""
    if matches is None:
        return Reason.UNKNOWN
    return None if matches else Reason.PRICE


def _first_text(facts: _Facts, signer: sender.Sender) -> Reason | None:
    msg = facts.message
    if not msg.body:
        return Reason.UNKNOWN
    if autobuild._needs_rebuild(msg, facts.lead, signer):
        if not msg.body.endswith(f"\n\n{letter.block(signer)}"):
            return Reason.SIGNATURE
        return Reason.REBUILD
    if letter.subject_problem(msg.subject) is not None:
        return Reason.REBUILD
    return None


def _content(
    row: resume_rows.ResumeRow, facts: _Facts, signer: sender.Sender, current: chain.Chain
) -> Reason | None:
    if signer.missing:
        return Reason.UNKNOWN
    if row.first and (problem := _first_text(facts, signer)) is not None:
        return problem
    values = letter.values_of(facts.lead, facts.host)
    if row.first:
        return _price_reason(letter_price.first_matches(facts.message, signer, current, values))
    step = letter.template_step(row.step)
    if step not in current.steps:
        return Reason.UNKNOWN
    reference = followup_texts.text_of(None, current, step, values)
    chosen = followup_texts.choose(
        facts.link.followups, current, step, values, followup_texts.unbuilt(signer)
    )
    if chosen.problem and not chosen.replaced:
        return Reason.REBUILD
    return _price_reason(letter_price.matches(chosen.body, reference))


def _first_box(choice: mailbox.Choice) -> Reason:
    if choice.sender is not None:
        return Reason.READY
    words = choice.refusal
    if limits.DIRECTION_UNREAD in words:
        return Reason.UNKNOWN
    daily = (mailbox.TOMORROW, limits.DIRECTION_SPENT, limits.DOMAIN_SPENT, limits.BOX_CUT)
    if any(part in words for part in daily):
        return Reason.CAP
    unavailable = (
        mailbox.SILENT,
        limits.DOMAIN_PAUSED,
        limits.DOMAIN_YOUNG,
        limits.DOMAIN_ELSEWHERE,
    )
    return Reason.BOX if any(part in words for part in unavailable) else Reason.UNKNOWN


async def _box(
    session: AsyncSession, row: resume_rows.ResumeRow, msg: MessageModel, now: datetime
) -> Reason:
    if not row.first and msg.sender_id is None:
        return Reason.BOX
    choice = await mailbox.choose(
        session,
        msg,
        stage=Stage.SALES,
        thread_sender_id=None if row.first else msg.sender_id,
        now=now,
    )
    if row.first:
        return _first_box(choice)
    if choice.sender is None:
        return Reason.BOX
    wait = await followup_caps.wait(session, choice.sender.id, now)
    return Reason.CAP if wait is not None else Reason.READY


async def _decide(
    session: AsyncSession, waiting: list[resume_rows.ResumeRow], now: datetime
) -> list[Decision]:
    facts = await _facts(session, [row.message_id for row in waiting])
    leads = [item.lead for item in facts.values()]
    known = await load_known(session, leads, now)
    stopped = {lead.id for lead in leads if _stoplisted(lead, known)}
    shut = await accept_all.closed_for(session, leads, now=now)
    settings = await sender.read(session)
    chains: dict[tuple[int | None, str], chain.Chain] = {}
    boxes: dict[tuple[bool, int | None], Reason] = {}
    result = []
    for row in waiting:
        item = facts.get(row.message_id)
        if item is None:
            result.append(Decision(row, Reason.UNKNOWN))
            continue
        reason = _recipient(row, item, stopped, shut)
        if reason is None:
            key = (item.link.chain_hypothesis_id, item.link.language)
            if key not in chains:
                chains[key] = await chain.of_set(session, *key)
            reason = _content(row, item, settings.in_language(item.link.language), chains[key])
        if reason is None and window.zone_of(zones_of(item.lead)) is None:
            reason = Reason.ZONE
        if reason is None:
            box = (row.first, None if row.first else item.message.sender_id)
            if box not in boxes:
                boxes[box] = await _box(session, row, item.message, now)
            reason = boxes[box]
        result.append(Decision(row, reason))
    return result


def _recipient(
    row: resume_rows.ResumeRow, facts: _Facts, stopped: set[int], shut: accept_all.Closed
) -> Reason | None:
    if facts.lead.id in stopped or autobuild._closed(facts.lead, facts.host):
        return Reason.CLOSED
    return _address(facts.lead, shut) if row.first else None


async def reasons(session: AsyncSession, *, now: datetime | None = None) -> list[Decision]:
    """Все ожидания в порядке resume_rows, с одной причиной на каждое письмо."""
    moment = (now or datetime.now(UTC)).astimezone(UTC)
    with session.no_autoflush:
        waiting = await resume_rows.rows(session, now=moment)
        ordinary = [row for row in waiting if row.manual_thread_id is None]
        decisions = iter(await _decide(session, ordinary, moment) if ordinary else [])
        return [
            Decision(row, Reason.MANUAL) if row.manual_thread_id is not None else next(decisions)
            for row in waiting
        ]
