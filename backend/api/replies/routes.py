"""Подтверждение разбора цены человеком.

Ветка, без которой не держится приёмка: требование говорит, что разбор
с недостаточной уверенностью уходит в ручную очередь, а не в базу.
Здесь эта очередь и заканчивается.

**Подтверждение человека сильнее любой уверенности модели.** Подтверждая,
человек видит исходный текст письма рядом с разобранным — так устроена
карточка диалога, — и его решение кладёт цену в карточку донора
независимо от того, что насчитала модель.

**Уверенность модели при этом не переписывается.** Она осталась тем, что
модель сказала, и стереть её значило бы потерять единственный след,
по которому потом видно, часто ли она ошибается.

**Разбор — именованное действие.** Смотреть цены может каждый (так в ТЗ),
подтверждать — действие `prices`. Названо отдельно не чтобы отобрать,
а чтобы на вопрос «кто подтверждает цены» отвечал список действий,
а не чтение обработчиков.

**Вложение ответа скачивается здесь же, под правом смотреть:** прайс
файлом — то же содержимое переписки, что и текст письма. Отдаётся оно
только на скачивание (`download.py`), никогда — на показ. Показывается —
текст, прочитанный из него на сервере (`replies/attachment_text.py`).

**Ответы без письма — тоже здесь и под тем же правом** (28.09.2026). Приём
сохранял их с первого дня, а видеть их было негде: сохранённый и невидимый
ответ — тот же «донор не ответил», только без шанса заметить.

**Ответ в переписке продаж — ещё и с правом «Продажи»** (решение Anthony
10.10.2026, П2): его вложения, разбор и лид без него — 403 словами
(`api/stage_access.py`). У ответа без письма этап — по нашему адресу, на который
он пришёл (`replies/recipient_stage.py`, ревью стыков 12.10.2026): ответ на ящик
продаж без права не виден в списке «Не привязаны» и не открывается по номеру;
нашего адреса среди его адресов нет — этапа нет, и он виден, как был. С 02.11.2026 так же
ответы Этапа 2 и право «Рекламодатели»; лиды файлом — данные этого этапа целиком.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.deps import actor, db_session, needs
from backend.api.replies import lead_kommo_api
from backend.api.replies.download import download_headers
from backend.api.replies.schemas import (
    AttachmentText,
    Calibration,
    LeadRefused,
    LeadSent,
    LeadTaken,
    ReviewBody,
    Reviewed,
    UnboundCard,
    UnboundView,
    VersionCalibration,
)
from backend.api.stage_access import STAGE_ONE, STAGE_TWO, on_reply
from backend.config import outreach as outreach_cfg
from backend.features.access.permissions import visible_stages
from backend.features.access.repository import AccessRepository
from backend.features.core.domain import AuditAction, Permission
from backend.features.core.models.access import UserModel
from backend.features.core.models.outreach import ReplyModel
from backend.features.lead_kommo import handoff as lead_kommo
from backend.features.replies import lead_handoff, lead_refusal, unbound
from backend.features.replies.attachments import ReplyFiles
from backend.features.replies.calibration import calibrate
from backend.features.replies.confirmation import (
    ConfirmedPrice,
    confirmed_payment,
    confirmed_price,
    refuse_superseded,
)
from backend.features.replies.donor_card import reply_details
from backend.features.replies.extract import PLACEMENT_DECLINES, PLACEMENT_SELLS, WITHOUT_PRICE
from backend.features.replies.repository import ReplyRepository
from backend.shared.queue import LEAD_JOB, quick_queue, with_retries

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/replies", tags=["ответы"])

_reviewer = Depends(needs(Permission.PRICES))
_viewer = Depends(needs(Permission.VIEW))
#: Ответ по номеру: у ответа в переписке продаж и Этапа 2 — ещё право этапа (П2).
_reply_reviewer = Depends(on_reply(Permission.PRICES))
_reply_viewer = Depends(on_reply(Permission.VIEW))


@router.get("/leads.csv", summary="Лиды файлом", dependencies=[STAGE_TWO])
async def export_leads(
    taken: bool | None = Query(None, description="только взятые (true) или ждущие (false)"),
    since: datetime | None = Query(None, description="получены не раньше"),
    until: datetime | None = Query(None, description="получены раньше"),
    tz: str | None = Query(
        None, max_length=64, description="пояс времени в файле, как у браузера; пусто — UTC"
    ),
    _: UserModel = _reviewer,
    session: AsyncSession = Depends(db_session),
) -> Response:
    """Лиды — ответы людей на оффер рекламодателю — файлом CSV, новые первыми.

    Поля те же, что в теле вебхука: одно описание лида на оба пути передачи.
    Файл — для Excel: заголовки словами, точка с запятой, UTF-8 с меткой, время —
    как на экране, в поясе браузера (`tz`, `lead_handoff.to_csv`).
    Право — того, кто ведёт лиды: в файле переписка с адресами (ревью #160).
    Строк больше потолка — файл обрезан, и заголовок это говорит.
    """
    zone = lead_handoff.zone_named(tz)
    limit = lead_handoff.EXPORT_LIMIT
    cards = await lead_handoff.leads(
        session, taken=taken, since=since, until=until, limit=limit + 1
    )
    stamp = datetime.now(UTC).strftime("%Y-%m-%d")
    return Response(
        content=lead_handoff.to_csv(cards[:limit], zone),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="leads-{stamp}.csv"',
            "X-Export-Rows": str(min(len(cards), limit)),
            "X-Export-Truncated": "1" if len(cards) > limit else "0",
        },
    )


@router.get(
    "/calibration",
    response_model=Calibration,
    summary="Калибровка разбора",
    dependencies=[STAGE_ONE],
)
async def calibration(
    _: UserModel = _viewer,
    session: AsyncSession = Depends(db_session),
) -> Calibration:
    """Предложение модели против решения человека — по версиям промпта.

    Считается там, где смотрел человек: автоматически положенная цена
    сверки не имеет и идёт отдельным числом.
    """
    return Calibration(
        versions=[
            VersionCalibration(
                version=score.version,
                reviewed=score.reviewed,
                as_is=score.as_is,
                edited=score.edited,
                wrong=score.wrong,
                auto_stored=score.auto_stored,
                waiting=score.waiting,
            )
            for score in await calibrate(session)
        ]
    )


@router.get("/unbound", response_model=UnboundView, summary="Ответы без письма, по странице")
async def unbound_replies(
    user: UserModel = _viewer,
    session: AsyncSession = Depends(db_session),
    page: int = Query(default=1, ge=1, le=1_000_000, description="страница, с единицы"),
    limit: int = Query(
        default=unbound.PAGE_SIZE, ge=1, le=unbound.MAX_PAGE_SIZE, description="ответов на странице"
    ),
) -> UnboundView:
    """Ответы, которые не привязались ни к одному нашему письму, — новые первыми.

    У каждого — почему не привязан: меткой в несколько слов и словами целиком, где сказано,
    кого по ответу искать — донора, рекламодателя или лида, по нашему адресу, на который он
    пришёл, — и вложения сведениями: сам
    файл скачивается тем же маршрутом, что у ответа в переписке. Страница —
    номером, размер называет сервер, как у очереди форм. Ответы на ящики продаж —
    только с правом «Продажи» (П2): страница и число — видимых этапов.
    """
    stages = visible_stages(actor(user))
    rows = await unbound.page(session, stages=stages, page=page, size=limit)
    # Вложения — одним запросом на страницу и без самих файлов.
    files = await ReplyFiles(session).listed(reply.id for reply in rows)
    # Направление ответа — кого по нему ищут — одним вопросом о доменах на страницу.
    directions = await unbound.stages_of(session, rows)
    return UnboundView(
        rows=[
            UnboundCard.of(reply, files.get(reply.id, ()), directions.get(reply.id))
            for reply in rows
        ],
        total=await unbound.total(session, stages=stages),
        page=page,
        limit=limit,
    )


@router.get(
    "/{reply_id}/attachments/{attachment_id}",
    summary="Вложение ответа — файлом на скачивание",
    response_class=Response,
    responses={200: {"content": {"application/octet-stream": {}}, "description": "Файл"}},
)
async def attachment(
    reply_id: int,
    attachment_id: int,
    _: UserModel = _reply_viewer,
    session: AsyncSession = Depends(db_session),
) -> Response:
    """Файл, присланный донором, — только на скачивание.

    Тип, который назвал отправитель, в ответ не идёт: присланный HTML,
    открытый с нашего адреса, выполнился бы на странице с пропуском
    сотрудника.
    """
    found, data = await ReplyFiles(session).file(reply_id, attachment_id)
    return Response(
        content=data,
        media_type="application/octet-stream",
        headers=download_headers(found.name, found.id),
    )


@router.get(
    "/{reply_id}/attachments/{attachment_id}/text",
    response_model=AttachmentText,
    summary="Текст вложения ответа — что из файла прочитано",
)
async def attachment_text(
    reply_id: int,
    attachment_id: int,
    _: UserModel = _reply_viewer,
    session: AsyncSession = Depends(db_session),
) -> AttachmentText:
    """Текст, прочитанный из файла донора, — или словами, почему его нет.

    Файл ответа, принятого раньше, чем файлы начали читаться, читается здесь,
    по первому запросу, и прочитанное записывается: второй показ его не читает.
    """
    found = await ReplyFiles(session).text_of(reply_id, attachment_id, now=datetime.now(UTC))
    answer = AttachmentText(name=found.name, text=found.text, note=found.text_note)
    await session.commit()
    return answer


@router.post("/{reply_id}/lead", response_model=LeadTaken, summary="Взять лид в работу")
async def take_lead(
    reply_id: int,
    author: UserModel = _reply_reviewer,
    session: AsyncSession = Depends(db_session),
) -> LeadTaken:
    """Ответ рекламодателя — в работу. Цену в нём не разбирают, его ведёт человек.

    Право то же, что у разбора цены: ответы, ждущие человека, разбирает
    один и тот же человек, какого бы этапа они ни были. Решения модели — парковку
    лида и отказ по этому ответу — человек снимает этим же нажатием (`lift_model_marks`).
    """
    repository = ReplyRepository(session)
    reply = await repository.reply(reply_id)
    await lead_refusal.lift_model_marks(session, reply, refusal=True)
    taken_at = await repository.take_lead(reply, by=author.email)
    await session.flush()
    await lead_refusal.cover_earlier(
        session, reply
    )  # ранние ждущие того же диалога — тоже в работе
    stage = await repository.stage_of(reply)
    await AccessRepository(session).record(
        AuditAction.LEAD_TAKEN,
        author_id=author.id,
        target=f"reply:{reply_id}",
        details={"действие": "лид взят в работу", "от кого ответ": reply.from_email},
        stage=stage,
    )
    # Сделка в Kommo — строкой в той же транзакции, задача — после коммита (`lead_kommo_api`).
    kommo_row = await lead_kommo_api.start_on_take(session, reply, stage, by=author.email)
    await session.commit()
    logger.info("лиды: ответ №%s взят в работу", reply_id)
    kommo = await lead_kommo_api.queue_after_take(kommo_row)
    # Передача в CRM — после записи: задача читает лид из базы, и взятым он
    # должен быть уже там. Номер события — номер лида: повтор «взять» отказан
    # выше, второй передачи по кнопке «взять» не бывает.
    handoff = "off"
    if outreach_cfg.LEAD_WEBHOOK_URL:
        _enqueue_lead(reply_id, event_id=f"lead-{reply_id}")
        handoff = "queued"
    return LeadTaken(
        id=reply_id, reviewed_by=author.email, reviewed_at=taken_at, handoff=handoff, kommo=kommo
    )


@router.post("/{reply_id}/lead/refuse", response_model=LeadRefused, summary="Лид — в отказ")
async def refuse_lead(
    reply_id: int,
    author: UserModel = _reply_reviewer,
    session: AsyncSession = Depends(db_session),
) -> LeadRefused:
    """Ответ рекламодателя — в отказ (слово владельца 25.11.2026): лид перестаёт ждать человека,
    в CRM не уходит. Право — как у «взять»: лиды, ждущие человека, разбирает один человек.
    Уже взятый или уже в отказе — 409 словами (`ReplyRepository.open_lead`). Парковку модели —
    лид, которому пишет система, — отказ снимает первым, как «взять»; отказ модели — нет: лид
    и так в отказе."""
    repository = ReplyRepository(session)
    reply = await repository.reply(reply_id)
    await lead_refusal.lift_model_marks(session, reply, refusal=False)
    refused_at = await lead_refusal.refuse(repository, reply, by=author.email)
    await session.flush()
    await lead_refusal.cover_earlier(session, reply)  # ранние ждущие того же диалога — тоже в отказ
    await AccessRepository(session).record(
        AuditAction.LEAD_REFUSED,
        author_id=author.id,
        target=f"reply:{reply_id}",
        details={"действие": "лид — в отказ", "от кого ответ": reply.from_email},
        stage=await repository.stage_of(reply),
    )
    await session.commit()
    logger.info("лиды: ответ №%s — в отказ", reply_id)
    return LeadRefused(id=reply_id, reviewed_by=author.email, reviewed_at=refused_at)


@router.post("/{reply_id}/lead/send", response_model=LeadSent, summary="Передать лид в CRM ещё раз")
async def send_lead(
    reply_id: int,
    author: UserModel = _reply_reviewer,
    session: AsyncSession = Depends(db_session),
) -> LeadSent:
    """Повторная передача: вебхук настроили позже, получатель лежал дольше повторов очереди, или
    запись в Kommo отказала и её починили. Номер события вебхука новый — получатель отличит ручной
    повтор от повтора очереди. Сделка в Kommo уже есть или запись не подтверждена — Kommo не трогаем:
    вторая сделка не отзывается (`lead_kommo_api.send_again`)."""
    webhook = bool(outreach_cfg.LEAD_WEBHOOK_URL)
    if not webhook and not lead_kommo.enabled():
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "Передавать некуда — не заданы ни OUTREACH_LEAD_WEBHOOK_URL, ни OUTREACH_LEAD_KOMMO_TAG",
        )
    card = await lead_handoff.lead_card(session, reply_id)
    if card is None or not card.taken_at:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"Ответ №{reply_id} не взятый лид — передают лид, который кто-то ведёт",
        )
    sent = None
    if lead_kommo.enabled():
        reply = await ReplyRepository(session).reply(reply_id)
        sent = await lead_kommo_api.send_again(session, reply, by=author.email)
        if not webhook and not sent.moved:
            raise HTTPException(status.HTTP_409_CONFLICT, sent.words[:1].upper() + sent.words[1:])
    job_id = ""
    if webhook:
        stamp = datetime.now(UTC).strftime("%Y%m%d%H%M%S")
        job_id = _enqueue_lead(reply_id, event_id=f"lead-{reply_id}-{stamp}")
    return LeadSent(
        id=reply_id,
        job_id=job_id,
        kommo=sent.code if sent else None,
        kommo_words=sent.words if sent else None,
    )


def _enqueue_lead(reply_id: int, *, event_id: str) -> str:
    job = quick_queue().enqueue(LEAD_JOB, reply_id, event_id, job_id=event_id, **with_retries())
    logger.info("лиды: передача лида №%s поставлена (%s)", reply_id, event_id)
    return str(job.id)


@router.patch("/{reply_id}", response_model=Reviewed, summary="Подтвердить разбор цены")
async def review(
    reply_id: int,
    body: ReviewBody,
    author: UserModel = _reply_reviewer,
    session: AsyncSession = Depends(db_session),
) -> Reviewed:
    """Принять цену такой, какой её увидел человек.

    Цена и валюта проверяются правилами цены руками (`replies/confirmation.py`):
    не цена — отказ словами, до записи. Ответ, перекрытый более поздним принятым —
    с ценой, «не продаём» или «бесплатно», — тоже отказ: его подтверждение вернуло бы
    в карточку донора прежнее слово поверх последнего.

    Решение человека ложится в карточку донора временем самого ответа: последнее
    слово донора — по тому, когда он ответил (`donors/price.py`). Слово новее этого
    ответа оно не перебивает — тогда `stored_price` и `seller_answer` говорят, что
    в карточку не легло.
    """
    repository = ReplyRepository(session)
    reply = await repository.reply(reply_id)
    await refuse_superseded(session, reply)
    checked = confirmed_price(body.price_white, body.price_grey, body.currency)
    payment = confirmed_payment(body.payment_methods)

    await repository.confirm(
        reply,
        by=author.email,
        price_white=checked.white,
        price_grey=checked.grey,
        currency=checked.currency,
        payment_methods=payment,
    )

    if body.declines:
        reply.placement = PLACEMENT_DECLINES
    elif checked.main is None and reply.placement in WITHOUT_PRICE:
        # Пустые поля — «цены в письме нет», а не «не продаёт» и не «бесплатно» (для отказа
        # своя кнопка): догадка модели снимается, иначе переписка сочла бы её последним
        # словом донора, а карточка — нет (ревью #323).
        reply.placement = None
    stored, answer = await _to_donor_card(repository, reply, checked, declines=body.declines)

    await AccessRepository(session).record(
        AuditAction.PRICE_REVIEWED,
        author_id=author.id,
        target=f"reply:{reply_id}",
        details={
            "действие": "донор не продаёт размещения"
            if body.declines
            else "разбор цены подтверждён",
            "белая": str(checked.white) if checked.white is not None else None,
            "серая": str(checked.grey) if checked.grey is not None else None,
            "валюта": checked.currency,
            "уверенность модели": reply.confidence,
        },
        stage=await repository.stage_of(reply),
    )
    await session.commit()

    logger.info("разбор: ответ №%s подтверждён, цена в базу — %s", reply_id, stored)
    return Reviewed(
        id=reply_id, reviewed_by=author.email, stored_price=stored, seller_answer=answer
    )


async def _to_donor_card(
    repository: ReplyRepository, reply: ReplyModel, checked: ConfirmedPrice, *, declines: bool
) -> tuple[bool, str | None]:
    """Решение человека — в карточку донора, временем самого ответа: легла ли цена
    и какой ответ лёг на домен. Слово новее этого ответа не перебивается
    (`donors/price.py`) — тогда «не легла» и пусто."""
    domain_id = await repository.domain_of(reply)
    price = checked.main
    if domain_id is None or (price is None and not declines):
        return False, None
    # Список цен — тот, что лежит у ответа: человек решает главную цену,
    # а прочие цены письма им не правятся и идут в карточку как есть.
    stored = price is not None and await repository.store_price(
        domain_id=domain_id,
        price=price,
        currency=checked.currency,
        offers=reply.offers,
        at=reply.created_at,
        # Серая, оплата, срок и тип ссылки — как они лежат у ответа после решения.
        details=reply_details(reply),
    )
    answer = PLACEMENT_DECLINES if price is None else PLACEMENT_SELLS
    landed = await repository.record_seller_answer(
        domain_id=domain_id, answer=answer, reply_id=reply.id, at=reply.created_at
    )
    return stored, answer if landed else None
