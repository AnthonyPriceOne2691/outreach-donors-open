"""Автоответ мёртвого ящика лида продаж назвал, куда писать дальше: «Jane ушла, пишите olga@…».

Приём узнаёт такой автоответ (`replies/classify.DEAD_MAILBOX`: письмо автомата и «больше не
работает», «ящик не читается») и даёт ему вид «отказ доставки»: ящик лида мёртв, цепочка встаёт.
У доноров названный адрес ложится в контакты домена (`replies/redirect.follow`); у продаж
контактов нет — есть лиды, и адрес берёт модуль продаж (ревью стыков, круг 2): задача ответа
продаж (`replies.py`) читает его из написанного рукой и заводит лида той же компании тем же путём,
что «пишите другому» (`referral.from_answer`): очистка, исходный диалог закрыт, письмо — сборкой
для одного лида. Модель не зовётся.

**Какой адрес годится — правило приёма** (`redirect.sort_out`): не отправитель (мёртвый ящик),
не робот, не наш, годный по форме. Единственный новый адрес компании (`mail.of_company`)
проходит очистку. Несколько адресов, известный лид или отписка требуют решения человека.
Известный адрес сохраняем до выбора, чтобы его не заменил адрес из подвала письма.
Адрес на чужом домене — человеку словами: частный ящик бывшего
сотрудника — не адрес компании, и писать туда без человека нельзя (то же правило у доноров).
Бесплатная почта — тоже не домен компании, даже если на ней сам лид (решение владельца 13.10):
лид с gmail называет другой адрес на gmail — частный ящик, его заводит человек.

**Без фразы мёртвого ящика — ничего.** Отказ доставки почтовой службы тоже несёт адреса (кому не
доставлено, postmaster): лида из него не заводим. Фраза — та же, по которой приём узнаёт мёртвый
ящик (`replies/phrases`): сюда может прийти и такой отказ, если приём отдаст продажам все отказы.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.features.contacts.extract import EMAIL_RE
from backend.features.core.domain import SuppressionReason
from backend.features.core.models.ops import SuppressionModel
from backend.features.core.models.outreach import ReplyModel, SenderModel
from backend.features.replies import phrases, redirect
from backend.features.replies.quoting import written_by_hand
from backend.features.sales.mail import Linked, linked, of_company
from backend.features.sales.models import SalesLeadModel
from backend.features.sales.referral import Referred
from backend.features.sales.reply_routes import Decision, Route
from backend.features.sales.suppressions import holds_sales

#: Вид в снимке ответа: ответ разобран — повтор задачи его не берёт (`replies._not_ours`).
KIND = "dead_mailbox"
#: Начало причины у ответа.
DEAD = "ящик лида не читается"
#: Отказ доставки без фразы мёртвого ящика: адреса в нём — не новый человек.
NOT_DEAD = "отказ доставки — нового адреса в нём нет"

#: Лид из ответа на названный адрес: (адрес, имя) → что вышло (`referral.from_answer`).
Refer = Callable[[str | None, str | None], Awaitable[Referred]]


def _dead(body: str) -> bool:
    """«Больше не работает», «ящик не читается» — фраза мёртвого ящика в написанном рукой."""
    return bool(phrases.NO_LONGER_RE.search(body) or phrases.NOT_READ_RE.search(body))


async def colleague(
    session: AsyncSession, reply: ReplyModel, refer: Refer
) -> tuple[Decision, tuple[int, int] | None]:
    """Путь ответа и что сказать — и (гипотеза, лид), если новому лиду пора письмо."""
    body = written_by_hand(reply.raw_body)
    if not _dead(body):
        return Decision(Route.MANUAL, False, NOT_DEAD), None
    dialog = await linked(session, reply.thread_id)
    if dialog is None:
        return Decision(Route.MANUAL, True, f"{DEAD}: у диалога нет лида продаж"), None
    found = await _usable(session, reply, body, dialog)
    company = [address for address in found if of_company(address, dialog)]
    if company:
        return await _choose(session, dialog, company, refer)
    if found:
        where = ", ".join(found)
        said = f"{DEAD} — автоответ называет адрес на чужом домене {where}: лида заводит человек"
        return Decision(Route.MANUAL, True, said), None
    return Decision(Route.MANUAL, False, f"{DEAD} — другого адреса автоответ не назвал"), None


async def _choose(
    session: AsyncSession, dialog: Linked, company: list[str], refer: Refer
) -> tuple[Decision, tuple[int, int] | None]:
    """Выбираем только единственного нового коллегу, сохраняя все причины для человека."""
    notes = await _restrictions(session, dialog, company)
    if len(company) > 1:
        notes.insert(0, "названо несколько адресов компании")
    if notes:
        addresses = ", ".join(company)
        why = "; ".join(notes)
        said = f"{DEAD} — {addresses}: {why}; решает человек"
        return Decision(Route.MANUAL, True, said), None
    [address] = company
    referred = await refer(address, None)
    said = f"{DEAD} — автоответ назвал {address}: {referred.words}"
    return Decision(Route.REFERRAL, referred.waits, said), referred.ready


async def _restrictions(session: AsyncSession, dialog: Linked, company: list[str]) -> list[str]:
    """Проверяем названные адреса во всех гипотезах до создания лида."""
    email = func.lower(SalesLeadModel.email)
    rows = await session.execute(
        select(email, SalesLeadModel.hypothesis_id).where(email.in_(company))
    )
    known: dict[str, set[int]] = {}
    for address, hypothesis in rows.tuples():
        known.setdefault(address, set()).add(hypothesis)
    unsubscribed = await _unsubscribed(session, company)
    notes: list[str] = []
    for address in company:
        if address in known:
            other = known[address] - {dialog.lead.hypothesis_id}
            where = " другой гипотезы" if other else ""
            notes.append(f"{address} — уже лид{where}")
        if address in unsubscribed:
            notes.append(f"{address} — отписался, писать нельзя")
    return notes


async def _unsubscribed(session: AsyncSession, company: list[str]) -> set[str]:
    """Учитываем действующие отписки независимо от направления рассылки."""
    email = func.lower(SuppressionModel.email)
    rows = await session.scalars(
        select(email).where(
            email.in_(company),
            SuppressionModel.reason == SuppressionReason.UNSUBSCRIBED,
            holds_sales(datetime.now(UTC)),
        )
    )
    return set(rows)


async def _usable(
    session: AsyncSession, reply: ReplyModel, body: str, dialog: Linked
) -> tuple[str, ...]:
    """Общий фильтр убирает служебные адреса. Известных коллег проверяем после него."""
    named = tuple(dict.fromkeys(found.strip(".").lower() for found in EMAIL_RE.findall(body)))
    ours = await session.scalars(select(SenderModel.domain).distinct())
    found = redirect.sort_out(
        named,
        sender=reply.from_email or "",
        host=dialog.host,
        ours=ours.all(),
        known=[dialog.lead.email.lower()],
    )
    allowed = set(found.added) | set(found.elsewhere)
    return tuple(address for address in named if address in allowed)
