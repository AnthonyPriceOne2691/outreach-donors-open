"""Отправка одного письма из очереди.

Порядок шагов здесь — не стиль, а список оплаченных чужим опытом правил.

**Стоп-лист проверяется перед каждой отправкой, без исключений.** Не при
сборке очереди: между сборкой и нажатием кнопки проходят часы, и человек
за это время мог отписаться. Проверка при сборке остаётся — она экономит
вызовы модели, — но решает эта.

**Факт отправки пишется в базу до вызова почты, а не после.**
Иначе повтор после сбоя шлёт второе письмо тому же донору, а это жалоба
на спам. Поэтому письмо сначала переводится в «отправляется» и
фиксируется, и только потом уходит наружу.

**Перевод в «отправляется» — захват, а не запись** (ревью 28.09.2026).
Проверка «письмо в очереди» и перевод — один условный `UPDATE … RETURNING`:
чтением и записью два одновременных нажатия оба видели «в очереди» и оба
отдавали письмо почте. Тот же приём, что у захвата добивки (`followups.py`).

**Свой `Message-ID` пишется той же фиксацией** (`identity.py`). Обрыв
связи после того, как платформа приняла письмо, иначе оставил бы ушедшее
письмо без якоря: добивки не легли бы в его ветку, а ответ без метки
не нашёл бы его. Идентификатор и адрес ответа собираются ещё раньше —
до «отправляется»: отказ здесь означает настройку, а не почту, и письмо
должно остаться в очереди, а не повиснуть в «отправляется», не отправив
наружу ни байта.

**Отказ почты и обрыв связи — разные исходы.** Платформа сказала «нет» —
письмо точно не ушло, его можно вернуть в очередь. Связь оборвалась —
неизвестно, ушло или нет, и письмо остаётся в «отправляется»: человек
разберётся по журналу платформы. Вернуть его в очередь значило бы
отправить второе.

**DNS получателя молчит — письмо ждёт** (02.11.2026, `recipient_dns.py`). Отказ приходит
через минуты, и к этому времени письмо уже потратило лимит ящика и погасило цепочку. Спрашивается
до выбора ящика и захвата: письмо остаётся в очереди, ящик не занят, почта ничего не видела.

**Ящик выбирается в момент отправки**, а не при сборке: очередь общая,
и вставший ящик не должен блокировать свою часть. Это про первые письма:
добивка и ответ уходят только с ящика своей переписки и только своим путём
(`mailbox.py`).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from backend.features.core import stages, window
from backend.features.core.domain import MessageStatus, Stage
from backend.features.core.models.domain import DomainModel
from backend.features.core.models.donor import ContactModel
from backend.features.core.models.outreach import CampaignModel, MessageModel, SenderModel
from backend.features.letters import (
    compose,
    identity,
    mailbox,
    recipient_dns,
    reply_to,
    settle,
    site_role,
    stoplist,
    unsubscribe,
)
from backend.features.letters.chain import ANSWER_STEP
from backend.features.letters.donor_standing import Refusal, check_donor
from backend.features.letters.offer_standing import OfferRefused, check_offer
from backend.features.letters.outgoing_store import Files, OutgoingFiles
from backend.features.letters.send_refusals import (
    NoSenderError,
    NotQueuedError,
    NotReadyError,
    NotWritingError,
    OtherRoleError,
    OutsideWindowError,
    OwnPathError,
    RecipientDnsError,
    RejectedDonorError,
    RemovedAdvertiserError,
    SendError,
    StalePriceError,
    SuppressedError,
    UndecidedDonorError,
    UnknownZoneError,
    WithdrawnLinkError,
)
from backend.features.letters.transport import Mail, Outgoing, Transport, TransportError, of_stage

logger = logging.getLogger(__name__)

__all__ = [
    "NoSenderError",
    "NotQueuedError",
    "NotReadyError",
    "NotWritingError",
    "OtherRoleError",
    "OutsideWindowError",
    "OwnPathError",
    "RecipientDnsError",
    "RejectedDonorError",
    "RemovedAdvertiserError",
    "SendError",
    "SendOutcome",
    "Sending",
    "StalePriceError",
    "SuppressedError",
    "UndecidedDonorError",
    "UnknownZoneError",
    "WithdrawnLinkError",
    "check_ready",
    "own_headers",
]

#: Отказ при отправке (`donor_standing.py`, `offer_standing.py`) — классом: на отклонении,
#: снятых рекламодателе или ссылке, «не пишем» бизнесу ниши и «кому не пишем» цепочка
#: кончается, а ждущему решения человека или перезапроса цены письмо ждёт.
_DONOR_REFUSED: dict[Refusal, type[SendError]] = {
    Refusal.REJECTED: RejectedDonorError,
    Refusal.UNDECIDED: UndecidedDonorError,
    Refusal.NOT_WRITING: NotWritingError,
}
_OFFER_REFUSED: dict[OfferRefused, type[SendError]] = {
    OfferRefused.REMOVED: RemovedAdvertiserError,
    OfferRefused.DECLINED: RemovedAdvertiserError,
    OfferRefused.NOT_WRITING: NotWritingError,
    OfferRefused.UNDECIDED: UndecidedDonorError,
    OfferRefused.WITHDRAWN: WithdrawnLinkError,
    OfferRefused.SUPPLIER: WithdrawnLinkError,
    OfferRefused.EXAMPLE: NotWritingError,
    OfferRefused.STALE_PRICE: StalePriceError,
}


@dataclass(frozen=True, slots=True)
class SendOutcome:
    """Чем кончилась отправка."""

    message_id: int
    sender_email: str
    provider_message_id: str
    #: Ушло ли письмо на самом деле. У нулевого транспорта — нет.
    real: bool


def own_headers(message_id: int, *, sender_email: str, real: bool) -> identity.OwnHeaders:
    """Свой `Message-ID` и адрес ответа для письма `message_id` с ящика `sender_email`.

    Адрес ответа настоящей отправке обязателен: без метки ответ с чужого
    адреса не привязывается ни к чему и выглядит как «донор не ответил».
    Нулевому транспорту — нет: он никуда не пишет, и требовать ради него
    настроенный секрет значило бы не дать посмотреть экран.

    Путь один у письма донору, добивки и пробного письма себе (`probe.py`):
    иначе пробное письмо проверяло бы не то, что уйдёт донору.
    """
    try:
        own_id = identity.new_message_id(message_id, sender_email=sender_email)
    except identity.SenderAddressError as exc:
        raise SendError(str(exc)) from exc
    try:
        address: str | None = reply_to.address_for(message_id, sender_email=sender_email)
    except reply_to.ReplyAddressError as exc:
        if real:
            raise SendError(str(exc)) from exc
        logger.warning("письма: письмо №%s уходит без адреса ответа (%s)", message_id, exc)
        address = None
    return identity.OwnHeaders(message_id=own_id, reply_to=address)


def check_ready(body: str, *, what: str) -> None:
    """Громкая метка в тексте — отказ, а не предупреждение.

    Проверяется текст, а не нынешние настройки: письмо уходит таким,
    каким его утвердил человек. Отказ — словами для экрана; `what` —
    о каком письме речь, остальное объяснение одно на все письма.
    """
    unset = compose.unset_in(body)
    if unset:
        raise NotReadyError(f"{what} пока не отправить: {compose.unset_reason(unset)}")


@dataclass(frozen=True, slots=True)
class _Target:
    """Письмо вместе с тем, что нужно для отправки."""

    message: MessageModel
    host: str
    email: str
    #: Кому и от чьего имени — ответ этапа (`stages.recipient`).
    to: stages.Recipient
    #: Ящик и `Message-ID` прежней попытки — до захвата. Пусто у нового письма;
    #: у возвращённого человеком из «отправляется» — след попытки, которая
    #: могла уйти (`unknown_outcome.py`).
    before: tuple[int | None, str | None] = (None, None)
    #: Файлы письма (бывают у ответа) — прочитаны до «отправляется», как и заголовки.
    files: Files = ()


class Sending:
    """Отправка письма — транспортом, общим на все письма, или транспортом этапа
    письма (`ByStage`): у направления бывает своя учётка почтовой платформы."""

    def __init__(
        self, session: AsyncSession, transport: Mail, *, now: datetime | None = None
    ) -> None:
        self._session = session
        self._transports = transport
        self._now = now

    def _moment(self) -> datetime:
        return self._now or datetime.now(UTC)

    async def send(
        self,
        message_id: int,
        *,
        author_id: int | None = None,
        from_sender_id: int | None = None,
        in_reply_to: str | None = None,
    ) -> SendOutcome:
        """Отправить письмо из очереди.

        `from_sender_id` — ящик переписки, названный её путём: так уходят
        добивка и ответ. Переписку ведёт тот ящик, что её начал, и менять его
        на середине разговора значит попасть в спам и запутать собеседника.
        Без него письмо переписки не уходит вовсе (`mailbox.py`).
        """
        target = await self._target(message_id)
        try:  # не собрался транспорт этапа — отказ отправки, а не падение прохода
            transport = of_stage(self._transports, target.to.stage.value)
        except TransportError as exc:
            raise SendError(f"Почта этапа «{target.to.stage.value}» не собрана: {exc}") from exc
        await self._check_suppression(target)
        await site_role.check(self._session, target.message, target.to.stage, OtherRoleError)
        await self._check_review(target)
        check_ready(target.message.body or "", what=f"Письмо №{target.message.id}")
        if (no_link := unsubscribe.refusal(target.message, target.to.stage)) is not None:
            raise NotReadyError(no_link)  # без ссылки отписки — как без адреса в подписи
        await self._check_window(target)
        await self._check_recipient_dns(target, transport)
        sender = await self._sender(target, from_sender_id)
        own = own_headers(target.message.id, sender_email=sender.email, real=transport.real)

        # Факт отправки — в базе до вызова почты, и захватом: второй
        # одновременный запрос получает отказ здесь, а не письмо донору.
        await self._claim(target, sender, own)

        # Ответ почты может прийти уже в следующие сутки UTC.
        handed_at = self._moment()
        provider_id = await self._hand_over(target, sender, own, transport, in_reply_to=in_reply_to)
        await self._settle(
            target,
            sender,
            transport,
            moment=handed_at,
            provider_id=provider_id,
            author_id=author_id,
        )
        return SendOutcome(
            message_id=target.message.id,
            sender_email=sender.email,
            provider_message_id=provider_id,
            real=transport.real,
        )

    # --- шаги ---

    async def _target(self, message_id: int) -> _Target:
        rows = await self._session.execute(
            select(MessageModel, DomainModel.host, ContactModel.email, CampaignModel.stage)
            .join(DomainModel, DomainModel.id == MessageModel.domain_id)
            .join(CampaignModel, CampaignModel.id == MessageModel.campaign_id)
            .outerjoin(ContactModel, ContactModel.id == MessageModel.contact_id)
            .where(MessageModel.id == message_id)
        )
        found = rows.first()
        if found is None:
            raise SendError(f"Письма №{message_id} нет")

        message, host, email, stage = found
        if message.status is not MessageStatus.QUEUED:
            raise NotQueuedError(
                f"Письмо №{message_id} в состоянии «{message.status.value}», а не в очереди. "
                "Отправить можно только то, что ещё ждёт отправки"
            )
        to = await stages.recipient(self._session, message, stage, email, f"Письмо №{message_id}")
        if not to.email:
            raise SendError(
                f"У письма №{message_id} нет адреса получателя: контакт удалён после сборки "
                "очереди. Письмо стоит убрать и собрать очередь заново"
            )
        return _Target(
            message=message,
            host=host,
            email=to.email,
            to=to,
            before=(message.sender_id, message.internet_message_id),
            files=await OutgoingFiles(self._session).outgoing(message_id),
        )

    async def _claim(self, target: _Target, sender: SenderModel, own: identity.OwnHeaders) -> None:
        """Перевести письмо в «отправляется» — только если оно всё ещё в очереди.

        Статус из `_target` мог устареть: между чтением и записью успевает
        второй запрос — двойной щелчок, экран и консоль, проход добивок.
        Условие проверяет база, в том же `UPDATE`: второй ждёт блокировку
        строки, после фиксации первого видит «отправляется» и строку не берёт.
        Фиксация своя: между ней и почтой ничего не должно остаться
        незаписанным — и свой Message-ID в первую очередь.
        """
        claimed = await self._session.execute(
            update(MessageModel)
            .where(
                MessageModel.id == target.message.id,
                MessageModel.status == MessageStatus.QUEUED,
            )
            .values(
                status=MessageStatus.SENDING,
                sender_id=sender.id,
                internet_message_id=own.message_id,
            )
            .returning(MessageModel.id)
            # Прочитанное письмо получает новые значения, только если строка
            # захвачена. Сессия не сбрасывает прочитанное при фиксации, и без
            # этого возврат в очередь при отказе почты не записался бы — для
            # базы «не изменилось», и письмо застряло бы в «отправляется».
            .execution_options(synchronize_session="fetch")
        )
        if claimed.first() is None:
            raise NotQueuedError(
                f"Письмо №{target.message.id} уже не в очереди: его секундой раньше "
                "взяла другая отправка. Второе письмо тому же донору не уходит — "
                "чем кончилась первая, видно в очереди писем"
            )
        await self._session.commit()

    async def _check_review(self, target: _Target) -> None:
        """Решение человека проверяется при отправке, а не только при сборке.

        Между сборкой и отправкой человек может передумать: принять, вернуть в «предложен»,
        отклонить (Anthony, 24.09.2026), а донору из «кому не пишем» ТЗ не уходят ни письмо,
        ни добивка, ни перезапрос цены (`donor_standing.py`). Рекламодатели Этапа 2
        рассмотрения донора не проходят, у них своя проверка; можно ли писать лиду продаж —
        проверка модуля продаж (`stages.check_sales`).
        """
        if target.to.stage is Stage.ADVERTISERS:
            await self._check_advertiser(target)
            return
        if target.to.stage is Stage.SALES:  # лиду можно писать, письмо цело (`stages.SalesMail`)
            await stages.check_sales(self._session, target.message)
            return
        stages.donor_path(target.to.stage)
        refused = await check_donor(self._session, target.message, host=target.host)
        if refused is not None:
            raise _DONOR_REFUSED[refused.reason](refused.words)

    async def _check_advertiser(self, target: _Target) -> None:
        """Рекламодатель не снят (бизнес ниши — со «пишем» человека), площадка не из «кому
        не пишем», ссылка и цена — в порядке `offer_standing.py`. Письмо, которому ждать
        нечего, там же и останавливается."""
        refused = await check_offer(
            self._session, target.message, host=target.host, now=self._moment()
        )
        if refused is not None:
            raise _OFFER_REFUSED[refused.reason](refused.words)

    async def _check_window(self, target: _Target) -> None:
        """Окно получателя — если его задаёт политика этапа (`core/window.py`). Ответ
        в переписке окна и политики не ждёт: собеседник написал сам и ждёт ответа сейчас."""
        if target.message.step >= ANSWER_STEP:
            return
        what = f"Письмо №{target.message.id}"
        frame = (await stages.mail_policy(self._session, target.to.stage, what)).window
        late = window.check(frame, target.to.zones, self._moment())
        if late is not None:
            kind = UnknownZoneError if late.delay is None else OutsideWindowError
            raise kind(f"{what}: {late.words}", delay=late.delay)

    async def _check_recipient_dns(self, target: _Target, transport: Transport) -> None:
        """DNS получателя молчит — письмо ждёт (`recipient_dns.py`). Нулевому транспорту спрашивать
        незачем: он никуда не пишет. Ответ в переписке не ждёт: собеседник написал только что."""
        if not transport.real or target.message.step >= ANSWER_STEP:
            return
        if await recipient_dns.holds(target.email, now=self._moment()):
            domain = recipient_dns.domain_of(target.email)
            raise RecipientDnsError(
                f"Письмо №{target.message.id}: DNS домена {domain} не отвечает — отправка кончилась "
                "бы отказом. Письмо ждёт и уйдёт, когда домен ответит",
                delay=recipient_dns.WAIT,
            )

    async def _check_suppression(self, target: _Target) -> None:
        """Стоп-лист на двух уровнях: адрес блокирует себя, донор — все свои
        адреса. Требование «больше не пишите» сильнее отписки от адреса. Правило
        одно с перезапросом цены и пробным рекламодателем (`stoplist.holding`)."""
        held = await stoplist.holding(
            self._session,
            stage=target.to.stage,
            domain_ids=[target.message.domain_id],
            emails=[target.email],
        )
        if held:
            raise SuppressedError(
                f"Донору {target.host} писать нельзя: стоп-лист, причина "
                f"«{held[0].reason.value}». Письмо стоит убрать из очереди"
            )

    async def _sender(self, target: _Target, from_sender_id: int | None) -> SenderModel:
        """Ящик письма (`mailbox.py`): первое — любой свободный ящик этапа,
        добивка и ответ — только ящик своей переписки."""
        choice = await mailbox.choose(
            self._session,
            target.message,
            stage=target.to.stage,
            thread_sender_id=from_sender_id,
            now=self._moment(),
        )
        if choice.sender is not None:
            return choice.sender
        if choice.wrong_path:
            raise OwnPathError(choice.refusal)
        raise NoSenderError(choice.refusal)

    async def _hand_over(
        self,
        target: _Target,
        sender: SenderModel,
        own: identity.OwnHeaders,
        transport: Transport,
        *,
        in_reply_to: str | None = None,
    ) -> str:
        """Отдать письмо почте. Отказ возвращает письмо в очередь."""
        outgoing = Outgoing(
            message_id=target.message.id,
            to=target.email,
            from_email=sender.email,
            from_name=target.to.from_name(compose.values_for(host=target.host)["sender_name"]),
            reply_to=own.reply_to,
            subject=target.message.subject or "",
            body=target.message.body or "",
            internet_message_id=own.message_id,
            in_reply_to=in_reply_to,
            # Метка донора; у письма продаж — и номер письма: по нему страница
            # отписки подписывается «Отправителем» продаж на языке письма.
            unsubscribe_url=unsubscribe.letter_url(target.message, target.to.stage),
            attachments=target.files,
        )
        try:
            return await transport.send(outgoing)
        except TransportError as exc:
            # Почта сказала «нет» — эта попытка точно не ушла, и письмо можно
            # вернуть в очередь без риска отправить второе. Ящик и идентификатор —
            # прежние, а не этой попытки: повтор может пойти с другого домена,
            # а прежняя попытка, если была, могла уйти — по её следу событие
            # платформы запишет письмо ушедшим (`unknown_outcome.py`).
            target.message.status = MessageStatus.QUEUED
            target.message.sender_id, target.message.internet_message_id = target.before
            await self._session.commit()
            raise SendError(str(exc)) from exc
        except Exception:
            # Связь оборвалась: ушло или нет — неизвестно. Письмо остаётся
            # в «отправляется», потому что возврат в очередь означал бы
            # второе письмо тому же донору.
            logger.exception(
                "письма: письмо №%s осталось в состоянии «отправляется» — "
                "исход вызова почты неизвестен, разбирать по журналу платформы",
                target.message.id,
            )
            await self._session.commit()
            raise

    async def _settle(
        self,
        target: _Target,
        sender: SenderModel,
        transport: Transport,
        *,
        moment: datetime,
        provider_id: str,
        author_id: int | None,
    ) -> None:
        """Записать, что письмо ушло, — тем же путём, что и исход, выясненный
        позже событием платформы или человеком (`settle.py`)."""
        witness = settle.Witness(
            host=target.host,
            email=target.email,
            sender_email=sender.email,
            transport=transport.name,
            real=transport.real,
        )
        await settle.record_sent(
            self._session,
            target.message,
            moment=moment,
            provider_id=provider_id,
            author_id=author_id,
            witness=witness,
        )
        await self._session.commit()
