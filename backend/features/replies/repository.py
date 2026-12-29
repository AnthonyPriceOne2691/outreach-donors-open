"""Запросы под приём ответов.

Собраны здесь по той же причине, что у остальной рассылки: ни конвейер,
ни веб-слой не должны знать, из скольких таблиц складывается «этот ответ
относится к тому письму».
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from backend.features.contacts.dead import bury, bury_address
from backend.features.core import stages
from backend.features.core.domain import (
    ContactSource,
    MessageStatus,
    ReplyKind,
    Stage,
    SuppressionReason,
    ThreadStatus,
)
from backend.features.core.models.domain import DomainModel
from backend.features.core.models.donor import ContactModel
from backend.features.core.models.ops import SuppressionModel
from backend.features.core.models.outreach import (
    CampaignModel,
    MessageModel,
    ReplyModel,
    ThreadModel,
)
from backend.features.replies import classify, lead_decision, outcome, robots, stage_rules
from backend.features.replies.binding import Binding
from backend.features.replies.donor_card import DonorCardWrites
from backend.features.replies.extract import Extracted
from backend.features.replies.inbound import Incoming, addresses_in, masked_for_log

logger = logging.getLogger(__name__)

#: Сколько адресов письма хранить. Наш — первым (конверт идёт раньше «кому»
#: и копии, `mime.from_form`); рассылка на сотню адресов в копии — не ответ
#: донора, и её копия ответу ни к чему.
MAX_TO_ADDRESSES = 10

# Отдельное пространство двухкомпонентных замков PostgreSQL для разбора ответов.
_PARSE_LOCK = 0x52504C59
# Простой с запасом на чтение вложений и ожидание модели.
PARSE_IDLE_MS = 15 * 60 * 1000


def _kept_addresses(incoming: Incoming) -> list[str]:
    """Адреса письма в том виде, в каком их хранит ответ: наш первым,
    не больше `MAX_TO_ADDRESSES`, каждый — в длину колонки адреса."""
    return [address[:255] for address in incoming.to[:MAX_TO_ADDRESSES]]


def _parsed(found: Extracted | None) -> dict[str, Any]:
    """Разобранное — полями ответа, все разом; без разбора — ничего: поля пусты."""
    if found is None:
        return {}
    return {
        "price_white": found.price_white,
        "price_grey": found.price_grey,
        "currency": found.currency,
        "payment_methods": list(found.payment_methods),
        "placement_days": found.placement_days,
        "link_type": found.link_type,
        "confidence": found.confidence,
    }


class UnknownReplyError(ValueError):
    """Ответа с таким номером нет."""


class NotAPriceError(ValueError):
    """Ответ рекламодателя: цены площадки в нём нет, подтверждать нечего."""


class LeadError(ValueError):
    """Решения по лиду не принять: ответ не лид, уже в работе или уже в отказе."""


@dataclass(frozen=True, slots=True)
class Addressee:
    """Наше письмо и всё, что нужно, чтобы применить последствия."""

    message: MessageModel
    thread: ThreadModel | None
    domain_id: int
    host: str
    stage: Stage


class ReplyRepository(DonorCardWrites):
    """Запросы приёма ответов; цена и ответ донора в его карточку — `donor_card`."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    # --- приём ---

    async def taken(self, inbound_message_id: str) -> ReplyModel | None:
        """Ответ, которым это письмо уже принято. `None` — письмо новое.

        Провайдер доставляет вебхуки «хотя бы один раз» и повторяет их
        при сбое; без этой проверки повтор дал бы второй ответ, второй
        разбор и второй платный вызов модели. Сам ответ, а не «да»: повтору
        нужно знать, шёл ли у него разбор цены (`parse_never_ran`).
        """
        if not inbound_message_id:
            return None
        found: ReplyModel | None = await self._session.scalar(
            select(ReplyModel).where(ReplyModel.inbound_message_id == inbound_message_id)
        )
        return found

    async def parse_never_ran(self, reply: ReplyModel) -> bool:
        """Ждёт ли ответ разбора цены, который так и не шёл.

        Разбор оставляет у ответа снимок модели (`model_parse`) всегда —
        и когда цена нашлась, и когда модель отказала: без снимка ответ
        не разбирался ни разу. Решение человека разбор заменяет: взятый
        им ответ модели не отдаётся. Так выглядит ответ, чей разбор
        не встал в очередь — очередь лежала в минуту вебхука.
        """
        if reply.kind is not ReplyKind.HUMAN or reply.model_parse is not None:
            return False
        if reply.reviewed_at is not None:
            return False
        return outcome.priced_by_model(await self.stage_of(reply))

    async def ours_by_internet_message_id(
        self, message_ids: Sequence[str]
    ) -> list[tuple[str, int]]:
        """Наши письма по их `Message-ID` — запасной путь привязки.

        Ищется наш собственный идентификатор, а не номер письма у платформы:
        в заголовках ответа донор возвращает то, что видел у себя в ящике, —
        токен `<…@…>`, — и сравнение точное, как у метки.
        """
        if not message_ids:
            return []
        rows = await self._session.execute(
            select(MessageModel.internet_message_id, MessageModel.id).where(
                MessageModel.internet_message_id.in_(list(message_ids))
            )
        )
        return [(str(found), message_id) for found, message_id in rows.all()]

    async def addressee(self, message_id: int) -> Addressee | None:
        """Кому мы писали этим письмом."""
        rows = await self._session.execute(
            select(MessageModel, DomainModel.host, CampaignModel.stage)
            .join(DomainModel, DomainModel.id == MessageModel.domain_id)
            .join(CampaignModel, CampaignModel.id == MessageModel.campaign_id)
            .where(MessageModel.id == message_id)
        )
        found = rows.first()
        if found is None:
            return None

        message, host, stage = found
        thread = (
            await self._session.get(ThreadModel, message.thread_id)
            if message.thread_id is not None
            else None
        )
        return Addressee(
            message=message,
            thread=thread,
            domain_id=message.domain_id,
            host=host,
            stage=stage,
        )

    async def stage_of(self, reply: ReplyModel) -> Stage | None:
        """Этап рассылки, на письмо которой ответили. `None` — ответ ни к чему
        не привязан. Порядок тот же, что у `domain_of`: диалог переживает
        удаление письма."""
        if reply.thread_id is not None:
            stage = await self._session.scalar(
                select(CampaignModel.stage)
                .join(ThreadModel, ThreadModel.campaign_id == CampaignModel.id)
                .where(ThreadModel.id == reply.thread_id)
            )
            if stage is not None:
                return stage
        if reply.message_id is None:
            return None
        found: Stage | None = await self._session.scalar(
            select(CampaignModel.stage)
            .join(MessageModel, MessageModel.campaign_id == CampaignModel.id)
            .where(MessageModel.id == reply.message_id)
        )
        return found

    async def domain_of(self, reply: ReplyModel) -> int | None:
        """Чей это донор.

        Сначала по диалогу, потом по письму. Порядок важен: связь письма
        стирается при его удалении (`ondelete="SET NULL"`), а диалог
        остаётся — и ответ, потерявший письмо, всё равно принадлежит
        своему донору.

        Найдено живым прогоном: подтверждение разбора срабатывало,
        а цена в карточку донора не попадала, потому что искали только
        через письмо.
        """
        if reply.thread_id is not None:
            thread = await self._session.get(ThreadModel, reply.thread_id)
            if thread is not None:
                return thread.domain_id

        if reply.message_id is not None:
            message = await self._session.get(MessageModel, reply.message_id)
            if message is not None:
                return message.domain_id

        return None

    # --- последствия ---

    async def suppress(self, email: str) -> None:
        """Адрес в стоп-лист. Донора целиком добавляет человек.

        Без этапа: отписка закрывает адрес на обоих этапах, как со страницы
        отписки и по жалобе. До 04.10.2026 сюда писался этап кампании, и
        отписавшийся донор оставался открыт для писем рекламодателям —
        читатели стоп-листа берут «пусто или свой этап» (находка «Продаж»).

        Срок не ставится и поставить его тут нечем: отписка бессрочна.
        Записи со сроком заводит только человек с экрана, и причины
        ему доступны другие — «вручную» и «поставщик»: ни она, ни строка этапа отписку не заменяет.
        """
        forever = SuppressionModel.stage.is_(None) & SuppressionModel.expires_at.is_(None)
        rows = await self._session.execute(
            select(SuppressionModel.id).where(SuppressionModel.email == email, forever)
        )
        if rows.first() is not None:
            return
        self._session.add(
            SuppressionModel(
                email=email,
                reason=SuppressionReason.UNSUBSCRIBED,
                created_by="приём ответов",
            )
        )

    async def mark_dead(self, incoming: Incoming, addressee: Addressee) -> None:
        """Похоронить адрес, который отказал (`contacts/dead.py`): у доноров и рекламодателей —
        контакт письма, у письма продаж — адрес, названный самим отказом (`_refused`).

        Контакт письма продаж — тот, кто ответил (секретарь, второй ящик), а письмо уходит
        лиду: похоронить контакт значило бы закрыть живой адрес, а адрес лида оставить
        первым у доноров (ревью стыков 12.10.2026). Адреса не узнать — не хороним ничего.
        """
        if addressee.stage is not Stage.SALES:
            await bury(self._session, addressee.message.contact_id)
            return
        for email in await self._refused(incoming, addressee):
            await bury_address(self._session, email)

    async def _refused(self, incoming: Incoming, addressee: Addressee) -> tuple[str, ...]:
        """Какой адрес отказал письму продаж: названный отчётом почты о недоставке
        (`X-Failed-Recipients`) — или сам ящик автоответа «больше не читается», если это
        лид переписки письма (модуль продаж — мостом почты, `stages.sales_lead_threads`).
        Отчёт без этого заголовка и чужой ящик — адреса не узнать: в тексте отчёта адрес
        пишет каждая почта по-своему, а ящик, ответивший за лида, — не адрес лида."""
        failed = addresses_in(incoming.header("X-Failed-Recipients"))
        if failed:
            return failed
        sender = incoming.from_email.strip().lower()
        threads = await stages.sales_lead_threads(self._session, sender) if sender else None
        if threads and addressee.message.thread_id in threads:
            return (sender,)
        logger.info(
            "приём: отказ на письмо продаж №%s — адреса, который отказал, не узнать: "
            "не хороним ничего",
            addressee.message.id,
        )
        return ()

    async def remember_answering_address(
        self, *, domain_id: int, email: str, now: datetime | None = None
    ) -> ContactModel | None:
        """Адрес, с которого ответили, — к контактам донора и как
        предпочтительный: дальше пишем тому, кто отвечает.

        **Адрес робота не запоминается** (`robots`): письмо от noreply без
        служебных фраз считается ответом человека — его увидит человек, —
        но предпочтительным адресом стал бы робот, и следующее письмо
        донору ушло бы в ящик, который письма выбрасывает. `None` —
        адрес не запомнен.
        """
        if robots.robot(email):
            logger.info(
                "приём: ответили с робота %s — адресом домена №%s он не становится",
                masked_for_log(email),
                domain_id,
            )
            return None
        moment = now or datetime.now(UTC)
        rows = await self._session.execute(
            select(ContactModel)
            .where(ContactModel.domain_id == domain_id)
            .where(ContactModel.email == email)
        )
        contact = rows.scalars().first()
        if contact is None:
            contact = ContactModel(domain_id=domain_id, email=email, source=ContactSource.MANUAL)
            self._session.add(contact)
            await self._session.flush()
        contact.last_replied_at = moment
        return contact

    async def mark_replied(self, thread_id: int | None) -> None:
        """Диалог отвечен человеком.

        Статус читает гейт молчания отбора (`runs/exclusions._silent`):
        ответивший донор не должен выпасть из новых прогонов на год как
        «писали, не ответил». До 28.09.2026 статус не ставил никто — гейт
        опирался на то, чего не бывало, а тест ставил статус руками
        в фикстуре и этого не видел.

        Отписку ответ не перебивает: она сильнее, и диалог, закрытый кнопкой
        отписки, отвеченным не становится.
        """
        if thread_id is None:
            return
        thread = await self._session.get(ThreadModel, thread_id)
        if thread is not None and thread.status is ThreadStatus.OPEN:
            thread.status = ThreadStatus.REPLIED

    async def stop_chain(self, thread_id: int | None) -> int:
        """Остановить цепочку: ни одного следующего письма этому донору.

        Гасится и то, что стоит в очереди, и **срок у уже отправленного**:
        добивка не лежит в очереди заранее, она рождается по сроку. Пока
        срок цел, ответивший донор получит следующее письмо — то самое
        неуважение, ради запрета которого правило и написано.

        Возвращает, сколько писем это затронуло. Ноль — обычное дело:
        до добивок доходит меньшинство диалогов.
        """
        if thread_id is None:
            return 0
        rows = await self._session.execute(
            select(MessageModel).where(MessageModel.thread_id == thread_id)
        )
        stopped = 0
        for message in rows.scalars().all():
            if message.status is MessageStatus.QUEUED:
                message.status = MessageStatus.STOPPED
                message.next_action_at = None
                stopped += 1
            elif message.next_action_at is not None:
                message.next_action_at = None
                stopped += 1
        return stopped

    async def mark_bounced(self, message: MessageModel) -> None:
        """Пометить наше письмо не дошедшим.

        Статус двигается только вперёд: подтверждение доставки, пришедшее
        с опозданием, не должно перебивать отказ.
        """
        if message.status in (MessageStatus.SENT, MessageStatus.DELIVERED):
            message.status = MessageStatus.BOUNCED

    # --- запись ответа ---

    def add(
        self,
        incoming: Incoming,
        *,
        verdict: classify.Verdict,
        thread_id: int | None,
        message_id: int | None,
        found: Extracted | None,
        bound: Binding,
    ) -> ReplyModel:
        """Записать ответ вместе с исходным текстом.

        Разобранное и вид с его причиной (`Verdict`) приходят одним значением, а не полями: восемь
        полей рядом означают, что одно из них однажды забудут передать,
        и письмо ляжет в базу без цены, которую из него достали.

        Адреса, на которые письмо пришло, пишутся у каждого ответа, а не только
        у непривязанного: по ним видно, на какой домен ответов и с какой меткой
        он пришёл, — это и есть ответ на вопрос «почему не привязался». Привязка —
        тоже одним значением: способ и причина ложатся рядом (`bound_by`, 24.11.2026).
        """
        reply = ReplyModel(
            thread_id=thread_id,
            message_id=message_id,
            kind=verdict.kind,
            kind_reason=verdict.reason,
            raw_body=incoming.text,
            inbound_message_id=incoming.message_id or None,
            from_email=incoming.from_email[:255],
            from_name=incoming.from_name[:255] or None,
            subject=incoming.subject[:512],
            to_addresses=_kept_addresses(incoming),
            unbound_reason=bound.unbound,
            bound_by=bound.way,
            **_parsed(found),
        )
        self._session.add(reply)
        return reply

    async def reply(self, reply_id: int) -> ReplyModel:
        found = await self._session.get(ReplyModel, reply_id)
        if found is None:
            raise UnknownReplyError(f"Ответа №{reply_id} нет")
        return found

    async def claim_parse(self, reply: ReplyModel) -> bool:
        """Занять разбор до фиксации снимка или отката попытки.

        Замок не мешает человеку подтвердить цену. PostgreSQL освобождает его
        и при остановке воркера с открытым соединением. Более короткий срок
        простоя, установленный для сессии, сохраняется.
        """
        await self._session.flush()
        await self._session.execute(
            text(
                "SELECT set_config('idle_in_transaction_session_timeout', "
                "LEAST(NULLIF(setting::integer, 0), :ms)::text, true) "
                "FROM pg_settings WHERE name = 'idle_in_transaction_session_timeout'"
            ),
            {"ms": PARSE_IDLE_MS},
        )
        taken = await self._session.scalar(
            select(func.pg_try_advisory_xact_lock(_PARSE_LOCK, reply.id))
        )
        if not taken:
            return False
        # Объект в сессии мог быть прочитан до коммита предыдущей попытки.
        await self._session.refresh(reply)
        return True

    async def confirm(
        self,
        reply: ReplyModel,
        *,
        by: str,
        price_white: Decimal | None,
        price_grey: Decimal | None,
        currency: str | None,
        payment_methods: list[str] | None,
        now: datetime | None = None,
    ) -> None:
        """Подтвердить разбор руками.

        **Подтверждение человека сильнее любой уверенности модели.**
        Уверенность при этом не трогаем: она осталась тем, что сказала
        модель, и переписать её значило бы стереть след — потом никто
        не проверит, часто ли модель ошибается.

        **Ответ рекламодателя подтвердить нельзя.** Цена из него легла бы
        в карточку донора, если сайт заодно донор: его расход стал бы ценой
        площадки. Отказ — до записи, а не после. Ответ лида продаж — тоже.

        **Оплата `None` — не тронута**: форма подтверждения её не показывает, и до
        12.10.2026 каждое подтверждение стирало оплату, которую нашла модель, — в
        карточку донора она не дошла бы ни разу (сверка ТЗ). Список — решение человека.
        """
        if not stage_rules.price_confirmable(await self.stage_of(reply), reply.id):
            raise NotAPriceError(
                f"Ответ №{reply.id} — от рекламодателя: это лид, а не цена площадки, "
                "и в карточку донора он не ложится. Вести его в переписке"
            )
        reply.price_white = price_white
        reply.price_grey = price_grey
        reply.currency = currency
        if payment_methods is not None:
            reply.payment_methods = payment_methods or None
        reply.reviewed_by = by[:128]
        reply.reviewed_at = now or datetime.now(UTC)

    async def take_lead(
        self, reply: ReplyModel, *, by: str, now: datetime | None = None
    ) -> datetime:
        """Взять ответ рекламодателя в работу.

        Лид — не цена: разбирать в нём нечего, решение одно — кто его ведёт.
        Кладётся туда же, где у донора подтверждение разбора (`reviewed_*`):
        «ждёт человека» у обоих этапов считается по одному полю.

        **Взятый второй раз — отказ, а не тихое «ещё раз взят».** Двое,
        открывших один лид, должны узнать друг о друге до письма клиенту,
        а не после.
        """
        await self.open_lead(reply)
        moment = now or datetime.now(UTC)
        reply.reviewed_by = by[:128]
        reply.reviewed_at = moment
        return moment

    async def open_lead(self, reply: ReplyModel) -> None:
        """Ответ — лид рекламодателя, и решения по нему ещё нет: его можно взять или отправить
        в отказ (`lead_refusal.refuse`). Иначе — `LeadError` словами: не лид, уже в работе, в
        отказе или у письма системы (`lead_decision.done`) — кем и когда. **Под замком строки**
        (ревью 25.11.2026): два нажатия разом прошли бы проверку оба — второе ждёт коммита первого
        и читает свежую строку. Парковку модели кнопки снимают до этой проверки."""
        await self._session.flush()  # своё незаписанное решение — в строку: refresh его не сотрёт
        await self._session.refresh(reply, with_for_update=True)
        stage = stage_rules.lead_stage(await self.stage_of(reply), reply.id)
        if reply.kind is not ReplyKind.HUMAN or stage is not Stage.ADVERTISERS:
            raise LeadError(
                f"Ответ №{reply.id} — не лид: лидом становится ответ человека на оффер "
                "рекламодателю. Ответ донора разбирают как цену"
            )
        if reply.reviewed_at is not None:
            raise LeadError(
                f"Лид по ответу №{reply.id} уже {lead_decision.done(reply.decision)} "
                f"{reply.reviewed_by} {reply.reviewed_at:%d.%m.%Y %H:%M} UTC"
            )
