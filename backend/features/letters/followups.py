"""Цепочка писем: когда уходит добивка и кому её больше не слать.

Три письма вместо одного — требование рассылки, а не удобство: на первое
отвечает меньшинство, и цепочка кончается там, где донор либо ответил,
либо явно попросил замолчать.

    первое письмо ушло → срок добивки на отправленной строке →
    проход забирает подошедшую, шлёт шаблон в тот же тред →
    срок следующей → ответ, отписка или отказ доставки гасят срок

Четыре решения, каждое из которых чинит свой способ навредить донору.

**Захват гасит срок до вызова почты.** `UPDATE ... RETURNING` ставит
`next_action_at = NULL` и фиксируется прежде, чем письмо уйдёт. Сбой
между захватом и почтой оставляет цепочку молчащей — это потерянная
добивка, и это несравнимо лучше, чем второе одинаковое письмо донору,
которое он справедливо пометит спамом.

**Кандидат — только отправленное и доставленное.** Ответ переводит
диалог и гасит срок, отписка и отказ доставки тоже: добивка не уходит
тому, кто уже ответил или попросил перестать.

**Добивка идёт с того же ящика, что и первое письмо.** Менять ящик
на середине переписки значит попасть в спам и запутать собеседника —
то же правило, что у ответа оператора из карточки диалога. Ящик
на паузе не заменяется другим: срок переносится, цепочка ждёт. Уходит
добивка только этим проходом: в общей очереди писем её нет, и пачка
её не берёт (`mailbox.py`).

**Свои потолки, а не дневной кап.** Дневной кап ящика считает первые письма; добивки идут
часовым потолком (21.09.2026) — чтобы сотня подошедших не ушла пачкой за минуту — и суточным
(11.11.2026, `outreach/followup_caps.py`) — чтобы завал выходных не ушёл с ящика за понедельник.
В общем капе backlog первых писем голодал бы цепочки, а цепочки съедали бы квоту новых доноров.
Потолки держат объём, а темп — пауза ящика (16.11.2026, `followup_pace.py`): ящик доноров и
рекламодателей отдаёт добивки по одной, с паузой от своего последнего письма любого вида.

**Добивка — в рабочие часы получателя** (16.11.2026, `followup_window.py`): у доноров и
рекламодателей окно и пояс — те же, что у первых писем автоотправки, у продаж — окно их политики
(с 17.11.2026 оно судится и здесь, до сборки текста; отправка судит его, как прежде). Вне окна срок
возвращается на открытие окна плюс сдвиг. Окно судится до потолков ящика.

**Этап без цепочки не захватывается.** Шаблон добивки выбирается по этапу уже после захвата, и
этап без шаблонов терял бы добивку: срок погашен, письма нет. Поэтому захват берёт этапы с цепочкой
файлами (`template.CHAINED`) и продажи, когда они подключены (текст их добивки — ответ модуля продаж
через мост `core/stages.py`); подошедшие добивки остальных проход называет вслух и не трогает —
срок цел и дождётся подключения этапа.

**Запрещённое в тексте добивки кончает её цепочку, а не проход** (ревью стыков 12.10.2026).
Метрика Ahrefs в собранном тексте (`guards`; у продаж — в подписи «Отправителя») роняла
весь проход, и погашенная захватом добивка пропадала молча. Теперь цепочка этого письма
кончается с причиной словами (`Chain.stop`), журнал говорит громко, проход идёт дальше.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta

from sqlalchemy import ColumnElement, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from backend.features.core import stages, window
from backend.features.core.domain import MessageStatus, Stage
from backend.features.core.models.domain import DomainModel
from backend.features.core.models.outreach import CampaignModel, MessageModel, SenderModel
from backend.features.core.stages import SALES_NOT_CONNECTED, SalesNotConnectedError
from backend.features.letters import (
    compose,
    followup_pace,
    followup_refusal,
    followup_window,
    guards,
    template,
    thread_first,
)
from backend.features.letters.building import attempt_of, followup_key, idempotency_key
from backend.features.letters.followup_pace import POSTPONE
from backend.features.letters.followup_report import PassReport
from backend.features.letters.sending import (
    NoSenderError,
    NotQueuedError,
    SendError,
    Sending,
    SuppressedError,
)
from backend.features.letters.transport import ByStage, MaybeSentError, Transport
from backend.features.outreach import followup_caps
from backend.features.outreach.repository import followup_pending

logger = logging.getLogger(__name__)


class FollowupError(RuntimeError):
    """Добивку отправить нельзя, и причина названа."""


def _due(moment: datetime) -> tuple[ColumnElement[bool], ...]:
    """Подошедшая добивка: письмо ждёт добивки (`followup_pending`), и срок наступил."""
    return (*followup_pending(), MessageModel.next_action_at <= moment)


def _chained(chained: tuple[Stage, ...]) -> ColumnElement[bool]:
    """Письмо рассылки этапа, у которого есть цепочка (`chained`).

    Подзапросом, а не соединением: захват блокирует строку письма, и
    соединение заперло бы заодно строку рассылки — под всеми её письмами.
    """
    campaigns = select(CampaignModel.id).where(CampaignModel.stage.in_(chained))
    return MessageModel.campaign_id.in_(campaigns)


@dataclass(frozen=True, slots=True)
class Claimed:
    """Захваченная добивка: что слать, кому и от чьего имени."""

    #: Письмо, после которого пришёл срок. Оно же — якорь треда.
    previous_id: int
    thread_id: int | None
    campaign_id: int
    domain_id: int
    contact_id: int | None
    sender_id: int | None
    step: int
    """Шаг, который предстоит отправить: у предыдущего письма плюс один."""
    host: str
    anchor: str | None
    """Наш `Message-ID` первого письма — по нему добивка ложится в его ветку.
    Пусто — у первого письма своего идентификатора нет (ушло до него)."""
    attempt: int = 1
    """Номер попытки цепочки — из ключа письма, после которого пришёл срок
    (`building.attempt_of`). У того он свой от первого письма потока: каждая
    добивка получает номер предыдущего письма, а первая — первого."""
    previous_key: str = ""  # ключ письма, после которого пришёл срок: у продаж в нём контакт


class Chain:
    """Правила цепочки на настоящей базе."""

    def __init__(
        self,
        session: AsyncSession,
        *,
        now: datetime | None = None,
        extra: tuple[Stage, ...] = (),
        rest: followup_pace.Rest | None = None,
    ) -> None:
        self._session = session
        self._now = now
        #: Чьи добивки проход берёт: этапы с цепочкой файлами и `extra` (продажи, когда подключены).
        self._take = _chained((*template.CHAINED, *extra))
        #: Паузы ящиков между письмами (`followup_pace.Rest`): добивки отдыхающих не захватываются.
        self._rest = rest

    def moment(self) -> datetime:
        """Минута прохода: заданная (тест) или нынешняя."""
        return self._now or datetime.now(UTC)

    async def claim(self) -> Claimed | None:
        """Забрать одну подошедшую добивку. `None` — слать сейчас некому.

        Срок гасится тем же запросом, которым строка выбирается: между
        «нашли» и «погасили» не должно быть места второму проходу.
        """
        moment = self.moment()
        awake = () if self._rest is None else self._rest.free(moment)
        pick = (
            select(MessageModel.id)
            .where(*_due(moment), self._take, *awake)
            .order_by(MessageModel.next_action_at, MessageModel.id)  # равный срок — по номеру
            .limit(1)
            .with_for_update(skip_locked=True)
            .scalar_subquery()
        )
        row = (
            await self._session.execute(
                update(MessageModel)
                .where(MessageModel.id == pick)
                .values(next_action_at=None)
                .returning(
                    MessageModel.id,
                    MessageModel.thread_id,
                    MessageModel.campaign_id,
                    MessageModel.domain_id,
                    MessageModel.contact_id,
                    MessageModel.sender_id,
                    MessageModel.step,
                    MessageModel.internet_message_id,
                    MessageModel.idempotency_key,
                )
            )
        ).first()
        if row is None:
            return None

        host = await self._host(row[3])
        await followup_refusal.clear(self._session, row[1], row[6] + 1)  # новая попытка — без следа
        anchor = await thread_first.anchor(self._session, row[1]) or row[7]
        if anchor is None:
            # Не отказ: напоминание без ветки лучше потерянного. Но и не
            # молча — у донора оно ляжет отдельным письмом.
            logger.warning(
                "добивки: %s — у первого письма нет своего Message-ID, "
                "добивка уйдёт без заголовков цепочки",
                host,
            )
        return Claimed(
            previous_id=row[0],
            thread_id=row[1],
            campaign_id=row[2],
            domain_id=row[3],
            contact_id=row[4],
            sender_id=row[5],
            step=row[6] + 1,
            host=host,
            anchor=anchor,
            attempt=attempt_of(row[8]),
            previous_key=row[8],
        )

    async def unchained(self) -> int:
        """Сколько подошедших добивок ждут этапа без цепочки. Срок у них цел."""
        total = await self._session.scalar(
            select(func.count()).select_from(MessageModel).where(*_due(self.moment()), ~self._take)
        )
        return int(total or 0)

    def rested(self, claimed: Claimed, letter_id: int) -> None:
        """Добивка `letter_id` отдана почте — ящик переписки отдыхает паузой после неё."""
        if self._rest is not None:
            self._rest.took(claimed.sender_id, letter_id, self.moment())

    async def hold(self) -> tuple[int, datetime | None]:
        """Подошедшим добивкам отдыхающих ящиков — срок на конец паузы своего ящика: срок в прошлом
        сторож «Добивки стоят» принял бы за вставший проход (`followup_pace.py`). Сколько их и когда
        освободится первый из этих ящиков."""
        if self._rest is None:
            return 0, None
        moment = self.moment()
        held, first = 0, None
        for box, until in self._rest.busy(moment).items():
            moved = await self._session.execute(
                update(MessageModel)
                .where(*_due(moment), self._take, MessageModel.sender_id == box)
                .values(next_action_at=until)
                .returning(MessageModel.id)
            )
            if found := len(moved.all()):
                held, first = held + found, until if first is None else min(first, until)
        return held, first

    async def restore(self, claimed: Claimed, *, delay: timedelta) -> None:
        """Вернуть срок: отправить сейчас не вышло, но цепочка жива.

        Так выглядит вставший ящик и временный отказ почты. Потерять
        добивку из-за чужой минутной беды нельзя, а слать её немедленно
        второй раз — тем более.
        """
        await self._session.execute(
            update(MessageModel)
            .where(MessageModel.id == claimed.previous_id)
            .values(next_action_at=self.moment() + delay)
        )
        await self._session.flush()

    async def stop(self, claimed: Claimed, words: str) -> None:
        """Цепочка кончилась с причиной `words`: срок погашен захватом; причина — у письма, после
        которого он пришёл, и у добивки шага, если её завела прошлая попытка («остановлено»)."""
        said = words[:256]
        await self._session.execute(
            update(MessageModel)
            .where(MessageModel.id == claimed.previous_id)
            .values(failure_reason=said)
        )
        if claimed.thread_id is not None:  # `== None` стал бы `IS NULL` — чужие письма
            await self._session.execute(
                update(MessageModel)
                .where(
                    MessageModel.thread_id == claimed.thread_id,
                    MessageModel.step == claimed.step,
                    MessageModel.status == MessageStatus.QUEUED,
                )
                .values(status=MessageStatus.STOPPED, failure_reason=said)
            )

    async def compose_letter(self, claimed: Claimed) -> compose.Letter:
        """Текст добивки: шаблон шага этапа рассылки с подстановками адресата.

        Модель не участвует — решение 21.09.2026. Запреты те же, что
        у первого письма: метрики Ahrefs в письмо не просачиваются
        (`guards`), незаполненная подстановка видна в тексте
        и останавливает отправку.

        **Тема — у отправленного первого письма, а не у шаблона добивки.**
        Переписка одна, и у адресата письма должны лежать одной веткой.
        Тема шаблона совпадала с первым письмом, только пока оно уходило
        темой по умолчанию: тема, поправленная на экране, или тема оффера
        с площадкой, которую пересчёт обхода успел сменить, давали добивку
        отдельной веткой — о другом, чем письмо, на которое она ссылается.
        """
        stage, audience = await self.stage_and_audience(claimed.campaign_id)
        if stage is Stage.SALES:  # шаг цепочки из базы — ответ модуля продаж (`stages.SalesMail`)
            body = (
                await stages.sales_followup(self._session, claimed.thread_id, claimed.step)
            ).body
            letter = compose.Letter(subject="", body=body, plain_body=body)
        else:
            rendered = compose.render(
                template.followup(claimed.step, stage, audience),
                compose.values_for(host=claimed.host, domain_id=claimed.domain_id),
            )
            letter = compose.assemble(rendered, {})
        guards.assert_no_metrics(letter.body)
        first = await thread_first.subject(self._session, claimed.thread_id)
        return replace(letter, subject=first) if first else letter

    async def materialize(self, claimed: Claimed, letter: compose.Letter) -> MessageModel:
        """Завести строку добивки. В очередь согласования она не идёт.

        Очередь писем — это место, где человек согласует первое письмо;
        добивка согласована вместе с ним, и её место в переписке,
        а не в очереди.

        Ключ — с номером попытки цепочки: добивка второй попытки (письма
        на следующий адрес после отказа) иначе получила бы ключ добивки
        первой и не вставилась бы в базу. У продаж в ключе ещё и контакт —
        два лида одной компании, — и он берётся из ключа предыдущего письма.
        """
        stage, _ = await self.stage_and_audience(claimed.campaign_id)
        existing = await self._session.scalar(
            select(MessageModel).where(
                MessageModel.thread_id == claimed.thread_id,
                MessageModel.step == claimed.step,
            )
        )
        if existing is not None:
            # Прошлая попытка сорвалась на вставшем ящике или отказе почты. Второй
            # строки быть не должно: у неё тот же ключ идемпотентности, и вставка
            # упала бы — а цепочка встала бы навсегда. Текст продаж — нынешний:
            # подпись и адрес «Отправителя» могли смениться с прошлой попытки.
            if stage is Stage.SALES and existing.status is MessageStatus.QUEUED:
                existing.subject, existing.body = letter.subject, letter.body
            return existing

        message = MessageModel(
            campaign_id=claimed.campaign_id,
            thread_id=claimed.thread_id,
            domain_id=claimed.domain_id,
            contact_id=claimed.contact_id,
            step=claimed.step,
            status=MessageStatus.QUEUED,
            subject=letter.subject,
            body=letter.body,
            idempotency_key=(
                followup_key(claimed.previous_key, claimed.step)
                if stage is Stage.SALES
                else idempotency_key(
                    stage=stage, host=claimed.host, step=claimed.step, attempt=claimed.attempt
                )
            ),
        )
        self._session.add(message)
        await self._session.flush()
        return message

    async def sent_this_hour(self, sender_id: int) -> int:
        """Сколько добивок и перезапросов цены ушло с этого ящика за последний час."""
        return await followup_caps.this_hour_of(self._session, sender_id, self.moment())

    async def day_wait(self, sender_id: int) -> timedelta | None:
        """Ящик выбрал суточный потолок добивок — сколько ждать до завтра; `None` — не выбрал."""
        rule = self._rest.by_box.get(sender_id) if self._rest is not None else None
        if rule is None:
            # Отдельный вызов Chain без предварительной загрузки ящиков.
            stage = await self._session.scalar(
                select(SenderModel.stage).where(SenderModel.id == sender_id)
            )
            policy = (
                stages.CURRENT
                if stage is None
                else await stages.mail_policy(self._session, stage, "Суточный лимит добивок")
            )
            cap = policy.followup_per_sender_per_day
        else:
            cap = rule.cap
        return await followup_caps.wait(self._session, sender_id, self.moment(), cap=cap)

    async def _host(self, domain_id: int) -> str:
        host = await self._session.scalar(
            select(DomainModel.host).where(DomainModel.id == domain_id)
        )
        if not host:
            raise FollowupError(f"У домена №{domain_id} нет имени — добивку некому адресовать")
        return str(host)

    async def stage_and_audience(self, campaign_id: int) -> tuple[Stage, str]:
        campaign = await self._session.get(CampaignModel, campaign_id)
        if campaign is None:
            raise FollowupError(f"Рассылки №{campaign_id} нет — добивка осиротела")
        return campaign.stage, campaign.audience


#: Сколько добивок проход откладывает сверх отданных почте: подошедшие все, но не без конца.
DEFERRED = 1000


async def _followup_policies(session: AsyncSession) -> dict[Stage, stages.MailPolicy]:
    """Получить правила до захвата. При отказе моста сроки Продаж остаются целыми."""
    what = "Правила добивок"
    policies: dict[Stage, stages.MailPolicy] = {}
    for stage in template.CHAINED:
        policies[stage] = await stages.mail_policy(session, stage, what)
    if await stages.sales_connected(session):
        try:
            policies[Stage.SALES] = await stages.mail_policy(session, Stage.SALES, what)
        except SalesNotConnectedError as exc:
            logger.warning("добивки: проход без продаж — %s", exc)
    return policies


async def send_due(
    session: AsyncSession,
    *,
    transport: Transport | ByStage,
    limit: int,
    now: datetime | None = None,
    gaps: followup_pace.Gaps | None = None,
    deferred: int = DEFERRED,
) -> PassReport:
    """Один проход: разослать подошедшие добивки.

    `limit` — сколько добивок отдать почте (`PassReport.handed`): подошедших бывает сотня, и подряд
    это всплеск, по которому почта судит рассылку хуже, чем по объёму. Отложенные (окно получателя,
    потолки ящика) в него не идут — до `deferred` за проход: 17.11.2026 добивки вне окна шли малыми
    порциями в минуту, и сторож назвал ящики молчащими. С ящика — не больше добивки за проход
    и пауза `gaps` после его последнего письма (по умолчанию — из настроек, `followup_pace.py`)."""
    policies = await _followup_policies(session)
    sales = (Stage.SALES,) if Stage.SALES in policies else ()
    moment = now or datetime.now(UTC)
    rest = await followup_pace.Rest.load(session, moment, gaps, policies=policies)
    chain = Chain(session, now=now, extra=sales, rest=rest)
    postman = Sending(session, transport, now=now)
    report = PassReport()

    for _ in range(limit + deferred):
        claimed = await chain.claim() if report.handed < limit else None
        if claimed is None:
            break
        # Срок погашен надёжно до вызова почты: упасть теперь можно
        # только в сторону «добивка не ушла», но не «ушла дважды».
        await session.commit()
        await _deliver(session, chain, postman, claimed, report)

    report.resting, report.free_at = await chain.hold()
    await session.commit()
    report.waiting = await chain.unchained()
    if report.waiting and not stages.sales_registered():
        # Вслух, пока модуль продаж к мосту не подключён: молчащая цепочка выглядит как «никто не
        # ответил». Подключён — сроки ждут его «подключены» (экран продаж), журнал не шумит каждый час.
        logger.warning(
            "добивки: %s подошли, срок не погашен — %s", report.waiting, SALES_NOT_CONNECTED
        )
    return report


async def _deliver(
    session: AsyncSession,
    chain: Chain,
    postman: Sending,
    claimed: Claimed,
    report: PassReport,
) -> None:
    """Одна добивка: проверить окно получателя, ящик и лейн, собрать текст, отдать почте."""
    if await followup_window.holds(session, chain, claimed, report) or await followup_pace.waits(
        session, chain, claimed, report
    ):
        return
    try:
        # Текст продаж собирается внутри: не подключены или цепочка неполна — срок вернётся.
        message = await chain.materialize(claimed, await chain.compose_letter(claimed))
        await session.commit()
        await postman.send(message.id, from_sender_id=claimed.sender_id, in_reply_to=claimed.anchor)
    except SuppressedError as exc:
        # Донор попросил не писать между первым письмом и сроком добивки.
        # Срок уже погашен захватом — цепочка кончилась сама.
        message.status = MessageStatus.STOPPED
        await session.commit()
        report.stopped += 1
        logger.info("добивки: %s — цепочка остановлена (%s)", claimed.host, exc)
        return
    except guards.ForbiddenContentError as exc:
        # Метрика в тексте добивки — у продаж в подписи «Отправителя»: письма нет, срок погашен
        # захватом. Цепочка кончается с причиной словами, проход идёт дальше, а не падает.
        await chain.stop(claimed, f"добивка шага {claimed.step} не ушла: {exc}")
        await session.commit()
        report.stopped += 1
        logger.warning("добивки: %s — цепочка остановлена: %s", claimed.host, exc)
        return
    except MaybeSentError as exc:
        # Могла уйти — повтор через час был бы вторым письмом тому же человеку.
        await session.commit()
        chain.rested(claimed, message.id)  # отдана почте — ящик отдыхает, как после ушедшей
        report.unknown += 1
        logger.warning("добивки: %s — исход неизвестен, повтора не будет (%s)", claimed.host, exc)
        return
    except NotQueuedError as exc:
        # Шаг уже решён другим путём: событие платформы записало ушедшей
        # добивку, которую человек вернул в цепочку (`unknown_outcome.py`).
        # Срок не возвращается — иначе проход раз в час приходил бы за ушедшей.
        await session.commit()
        logger.info("добивки: %s — шаг %s уже не в очереди (%s)", claimed.host, claimed.step, exc)
        return
    except (NoSenderError, SendError, SalesNotConnectedError) as exc:
        # Отказ почты этапу — как вставший ящик: срок возвращается, а не
        # теряется, даже если цепочку этапа подключат раньше его писем.
        await chain.restore(claimed, delay=window.postpone(exc, POSTPONE))  # окно — до открытия
        if followup_refusal.by_mail(exc):  # письмо было у почты — след сторожу «ящик молчит»
            followup_refusal.refused(message, exc, chain.moment(), report)
        await session.commit()
        report.postponed += 1
        logger.warning("добивки: %s — отложена (%s)", claimed.host, exc)
        return

    await session.commit()
    chain.rested(claimed, message.id)
    report.sent += 1
    logger.info("добивки: %s — ушёл шаг %s", claimed.host, claimed.step)
