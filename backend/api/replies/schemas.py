"""Что принимает и отдаёт подтверждение разбора — и список ответов без письма."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel, model_validator

from backend.api.threads.schemas import AttachmentCard
from backend.features.core.domain import ReplyKind, Stage
from backend.features.core.models.attachment import ReplyAttachmentModel
from backend.features.core.models.outreach import ReplyModel
from backend.features.replies import unbound


class ReviewBody(BaseModel):
    """Что человек решил про цену в ответе.

    Поля приходят целиком, а не правкой отдельных: «поправить серую цену»
    и «серой цены нет» на частичной правке неразличимы, а разница между
    ними — целая строка в базе.
    """

    #: Строкой, как вписал человек, или числом. Проверяет ядро — правилами цены
    #: руками (`replies/confirmation.py`): «сто евро» и «−5» получают отказ словами,
    #: а не английский отказ разбора схемы (проверка QA 10.10.2026).
    price_white: str | Decimal | None = None
    price_grey: str | Decimal | None = None
    currency: str | None = None
    #: Оплата: `None` (не прислана) — не правится, остаётся найденной моделью: форма
    #: подтверждения её не показывает, и до 12.10.2026 пустой список от неё стирал
    #: оплату у каждого подтверждённого ответа. Список — решение человека.
    payment_methods: list[str] | None = None
    #: Донор ответил «не продаём размещения». Для гест-постинга это ответ
    #: на главный вопрос письма, и он ложится на домен — поля цены при этом
    #: обязаны быть пустыми: «не продаём» с ценой — противоречие.
    declines: bool = False

    @model_validator(mode="after")
    def _declines_without_price(self) -> ReviewBody:
        if self.declines and (self.price_white is not None or self.price_grey is not None):
            raise ValueError(
                "«Не продаёт размещения» и цена вместе не бывают: уберите цену или снимите отметку"
            )
        return self


class Reviewed(BaseModel):
    """Итог подтверждения."""

    id: int
    reviewed_by: str
    #: Попала ли цена в карточку донора.
    stored_price: bool
    #: Что легло на домен как ответ донора: `sells`, `declines` или ничего.
    seller_answer: str | None = None


class LeadTaken(BaseModel):
    """Лид взят в работу: кто и когда — и ушёл ли он в CRM."""

    id: int
    reviewed_by: str
    reviewed_at: datetime
    #: «queued» — передача стоит в очереди; «off» — адрес вебхука не задан,
    #: лид остаётся в диалогах и в выгрузке CSV.
    handoff: str = "off"
    #: Сделка в Kommo (`api/replies/lead_kommo_api.py`): «queued» — задача в очереди; «later» —
    #: очередь не ответила, возьмёт проход; иное — состояние уже заведённой записи переписки
    #: («done» — сделка есть); пусто — передача лидов в Kommo не включена.
    kommo: str | None = None


class LeadRefused(BaseModel):
    """Лид в отказе: кто и когда. В CRM он не уходит."""

    id: int
    reviewed_by: str
    reviewed_at: datetime


class LeadSent(BaseModel):
    """Передача лида поставлена в очередь заново: вебхук и (или) сделка в Kommo."""

    id: int
    #: Задача вебхука; пусто — адрес вебхука не задан.
    job_id: str = ""
    #: Что с Kommo: «queued» / «later» — запись снова в работе; состояние записи — Kommo не тронут
    #: (сделка есть, запись не подтверждена); «off» — нечего передавать; пусто — Kommo не включён.
    kommo: str | None = None
    kommo_words: str | None = None


class AttachmentText(BaseModel):
    """Текст, прочитанный из файла донора. Экран рисует его как текст: разметка
    файла на нашей странице не исполняется, сам файл — только скачиванием."""

    name: str
    #: Пусто — текста нет; почему — в `note`.
    text: str | None
    #: Почему текста нет или чем он неполон — словами, для человека.
    note: str | None


class VersionCalibration(BaseModel):
    """Калибровка одной версии промпта разбора."""

    version: str
    reviewed: int
    as_is: int
    edited: int
    #: Поле → сколько раз человек его поправил.
    wrong: dict[str, int]
    #: Цена положена сама, без человека: сверять не с чем.
    auto_stored: int
    #: Ждут человека: решения ещё нет.
    waiting: int


class Calibration(BaseModel):
    """Что предложила модель против того, что решил человек, по версиям."""

    versions: list[VersionCalibration]


class UnboundCard(BaseModel):
    """Ответ, который не привязался ни к одному нашему письму.

    Всё, по чему человек ищет донора сам: от кого, на какой адрес, тема,
    текст и файлы — и почему приём не нашёл письма. Адрес отправителя —
    целиком: это внутренний экран, и по домену отправителя донора и ищут.
    """

    id: int
    received_at: datetime
    from_email: str | None
    #: На какие адреса пришло: конверт, «кому», копия — наш первым. Пусто
    #: у ответов, принятых до того, как адреса стали хранить.
    to: list[str]
    subject: str | None
    kind: ReplyKind
    #: Начало того, что написал человек, — одной строкой, без цитаты.
    preview: str
    #: Текст целиком — строка списка раскрывается в него.
    text: str
    attachments: list[AttachmentCard]
    #: Почему не привязан — код (`replies/binding.Unbound`). Пусто — причина
    #: не записана: ответ принят раньше, чем её стали сохранять.
    reason: str | None
    #: То же словами — и что с таким ответом делать.
    reason_text: str
    #: То же меткой в несколько слов — её несёт строка списка; слова целиком — по запросу.
    reason_short: str

    @classmethod
    def of(
        cls,
        reply: ReplyModel,
        files: Sequence[ReplyAttachmentModel] = (),
        stage: Stage | None = None,
    ) -> UnboundCard:
        """`stage` — направление ответа по нашему адресу (`unbound.stages_of`): слова причины
        называют, кого по нему ищут. Без направления — донора."""
        return cls(
            id=reply.id,
            received_at=reply.created_at,
            from_email=reply.from_email,
            to=list(reply.to_addresses or []),
            subject=reply.subject,
            kind=reply.kind,
            preview=unbound.preview(reply.raw_body),
            text=reply.raw_body,
            attachments=list(map(AttachmentCard.of, files)),
            reason=reply.unbound_reason,
            reason_text=unbound.explain(reply.unbound_reason, reply.to_addresses, stage),
            reason_short=unbound.explain_short(reply.unbound_reason, reply.to_addresses),
        )


class UnboundView(BaseModel):
    """Страница ответов без письма."""

    rows: list[UnboundCard]
    #: Сколько их всего, а не на этой странице: по нему экран считает
    #: страницы и отличает «ответов нет» от «на этой странице пусто».
    total: int
    #: Какая это страница (с единицы) и сколько на ней ответов: размер
    #: страницы задаёт сервер.
    page: int
    limit: int
