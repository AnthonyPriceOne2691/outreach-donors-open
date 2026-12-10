"""Приём ответов от почтовой платформы.

**Единственная ручка наружу без пропуска** — и потому единственная,
где защита описана отдельно (`docs/SECURITY.md`):

* секрет передаётся заголовком, а не в пути: в пути он утекает
  в журналы прокси и браузера. Годятся два заголовка: свой
  `X-Inbound-Secret` и `Authorization: Basic` с секретом паролем —
  второй нужен платформе, которая своих заголовков не шлёт (SendGrid
  Inbound Parse): адрес вебхука `https://inbound:СЕКРЕТ@домен/api/inbound/replies`
  клиент превращает в заголовок, и в строку запроса секрет не попадает;
* сравнение секрета постоянное по времени;
* тело ограничено по размеру **до** разбора, а не после, — и тогда, когда
  размер не объявлен: читается не больше потолка (`api/body.py`);
* частота ограничена, и считается раньше секрета: перебор секрета — тоже поток.

**Форма читается по точным байтам, а не разбором веб-фреймворка**
(`features/replies/form_data.py`): тот читает поля как UTF-8, не зная
кодировки письма, и отказывает полю больше мегабайта — а на отказ
платформа отвечает повторами и в конце концов бросает письмо.

**Отвечаем 200 всему, что приняли,** — включая непонятое. Платформа
повторяет доставку на любой не-2xx, и отказ на письме, которое мы всё
равно не сможем разобрать, превращается в бесконечный поток повторов.
Не-2xx остаётся для двух случаев, и в обоих повтор действительно нужен:
у нас не получилось сохранить — или не встал в очередь разбор цены (ниже).

**Разбор цены здесь не делается.** Он идёт задачей очереди: вызов модели
занимает секунды, платформа повторяет вебхук по таймауту, и платный
разбор внутри запроса означал бы повторные списания там, где сеть
подтормозила.

**Разбор, не вставший в очередь, — это 503, а не молчание.** Ответ к тому
времени уже сохранён, и повтор вебхука его не задвоит, — зато повтор
поставит разбор снова (`Accepted.to_parse`). Раньше недоступная очередь
роняла ручку пятисоткой, а повтор видел «уже принято» и не ставил ничего:
ответ навсегда оставался «ждёт разбора». Постановка идемпотентна — номер
задачи от номера ответа (`queue.parse_job_id`), и два повтора подряд
не дают двух платных разборов.

**Ответ лида продаж — в свою очередь** (`sales`, воркер `worker-sales`): его
вид разбирает модуль продаж, и часовой прогон доноров в общей очереди его
не держит. Правила постановки те же: одна задача на ответ, не встала — 503.

**Ответ без метки и цепочки ищет адресата по отправителю** (`replies/by_sender.py`),
и поиски соединяет здесь маршрут: контакты почты и лиды продаж. Почта модуль
продаж не импортирует (`.importlinter`), а веб-слой — может.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hmac
import logging
from collections.abc import Callable

from fastapi import APIRouter, Depends, Header, Request, Response, status
from redis.exceptions import RedisError
from rq import Queue
from rq.exceptions import DuplicateJobError
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.body import body_within
from backend.api.deps import db_session
from backend.api.inbound.schemas import Taken
from backend.config import outreach as cfg
from backend.features.replies.by_sender import SenderLookup, mail_letters
from backend.features.replies.form_data import FormError, read_form
from backend.features.replies.inbound import MAX_BODY_CHARS, Incoming, masked_for_log
from backend.features.replies.mime import incoming_from
from backend.features.replies.pipeline import Inbox
from backend.features.sales.reply_sender import lead_letters
from backend.shared.queue import (
    PARSE_JOB,
    SALES_REPLY_JOB,
    parse_job_id,
    quick_queue,
    sales_job_id,
    sales_queue,
    with_retries,
)
from backend.shared.sliding_window import SlidingWindow

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/inbound", tags=["приём ответов"])


#: Писем в минуту с одного адреса. Щедро для платформы и тесно для потока:
#: на всех доменах рассылки с их дневными потолками столько ответов за минуту
#: не приходит никогда.
RATE_PER_MINUTE = 120

#: Тело запроса целиком — предел письма у платформы приёма. Письмо режется
#: отдельно и позже; это потолок на всё вместе, включая вложения в форме.
MAX_REQUEST_BYTES = 30 * 1024 * 1024

#: Поиски адресата ответа без метки и цепочки (`replies/by_sender.py`): контакты писем
#: доноров и рекламодателей и лиды писем продаж.
SENDER_LOOKUPS: tuple[SenderLookup, ...] = (mail_letters, lead_letters)

_throttle = SlidingWindow()


class InboundRefusedError(Exception):
    """Письмо не принято. Сообщение говорит, почему."""


def _check_secret(given: str | None) -> None:
    """Секрет платформы. Сравнение постоянное по времени."""
    expected = cfg.INBOUND_SECRET
    if not expected:
        raise InboundRefusedError(
            "OUTREACH_INBOUND_SECRET не задан — принимать ответы нельзя: "
            "без секрета ручку наружу может дёрнуть кто угодно"
        )
    if not expected.isascii():
        # Заголовки HTTP бывают только ASCII: с таким секретом платформа
        # не сможет прислать верный заголовок никогда, и отказ выглядел бы
        # как «секрет не совпал» на каждом письме.
        raise InboundRefusedError(
            "OUTREACH_INBOUND_SECRET содержит символы вне латиницы — "
            "в заголовке HTTP такой секрет не передаётся. "
            "Сгенерировать годный: openssl rand -hex 32"
        )
    # Байты, а не строки: `compare_digest` на строке вне ASCII бросает TypeError, и
    # кириллица в заголовке или в пароле Basic давала любому анониму пятисотку с
    # трассировкой (аудит 10.10.2026). Это просто не тот секрет.
    if not given or not hmac.compare_digest(given.encode(), expected.encode()):
        raise InboundRefusedError("Секрет не совпал")


def basic_password(authorization: str | None) -> str | None:
    """Пароль из `Authorization: Basic`. Имя пользователя не проверяется:
    секрет один, и имя в адресе вебхука — только форма."""
    scheme, _, encoded = (authorization or "").partition(" ")
    if scheme.lower() != "basic" or not encoded:
        return None
    try:
        decoded = base64.b64decode(encoded.strip(), validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError) as exc:
        logger.warning("приём: заголовок Basic не разобрать (%s) — считаю, что секрета нет", exc)
        return None
    _, sep, password = decoded.partition(":")
    return password if sep else None


def given_secret(header: str | None, authorization: str | None) -> str | None:
    """Секрет из своего заголовка, а нет его — паролем из Basic."""
    return header or basic_password(authorization)


def _check_rate(client: str) -> None:
    if _throttle.count(client) >= RATE_PER_MINUTE:
        raise InboundRefusedError(f"Слишком часто: больше {RATE_PER_MINUTE} писем в минуту")
    _throttle.record(client)


def _too_large(response: Response, declared: str | None) -> Taken:
    logger.warning("приём: тело больше потолка (объявлено: %s) — отказ до разбора", declared)
    # Прежнее имя кода (`…_REQUEST_ENTITY_TOO_LARGE`) Starlette объявила
    # устаревшим: ветка отказа, не проверявшаяся ни одним тестом, упала бы
    # с его удалением пятисоткой — и платформа повторяла бы письмо без конца.
    response.status_code = status.HTTP_413_CONTENT_TOO_LARGE
    return Taken(accepted=False, reason="Письмо больше допустимого размера")


async def _queue_parse(reply_id: int | None, message_id: str, response: Response) -> str | None:
    """Поставить разбор цены — одну задачу на ответ. Причина — если не вышло.

    Разбор цены — задача очереди: платный вызов модели внутри вебхука
    означал бы повторные списания при таймауте платформы. Уже стоящая задача
    с тем же номером — не ошибка: это повтор вебхука застал разбор в очереди,
    и второй платный вызов модели не нужен. Не вставшая — ответ не 2xx,
    чтобы платформа повторила письмо: сохранённый ответ повтор не задвоит,
    а разбор поставит.
    """
    if reply_id is None:
        return None
    job_id = parse_job_id(reply_id, message_id)
    return await _queue(quick_queue, PARSE_JOB, reply_id, job_id, response, what="разбор цены")


async def _queue_sales(reply_id: int | None, message_id: str, response: Response) -> str | None:
    """Отдать ответ продаж своей очереди — по тем же правилам, что разбор цены."""
    if reply_id is None:
        return None
    job_id = sales_job_id(reply_id, message_id)
    return await _queue(
        sales_queue, SALES_REPLY_JOB, reply_id, job_id, response, what="разбор ответа продаж"
    )


async def _queue(
    queue: Callable[[], Queue],
    job: str,
    reply_id: int,
    job_id: str,
    response: Response,
    *,
    what: str,
) -> str | None:
    """Одна задача на ответ в названную очередь. Причина — если не вышло.

    Постановка — в пуле потоков: клиент Redis синхронный, а процесс API один, и зависший
    Redis держал бы в цикле событий всех, а не только этот вебхук (аудит 10.10.2026).
    """
    try:
        await asyncio.to_thread(_enqueue_once, queue, job, reply_id, job_id)
    except DuplicateJobError:
        # Задача с этим номером есть: стоит, идёт, ждёт повтора или хранит
        # итог (неделю, упавшая — дольше). Упавшую видно в её исходе, а сам
        # ответ без разбора остаётся «ждёт разбора» у человека.
        logger.info("приём: задача (%s) ответа №%s уже есть — второй не ставлю", what, reply_id)
    except RedisError as exc:
        logger.warning(
            "приём: %s ответа №%s не поставлен — очередь недоступна (%s). "
            "Ответ сохранён; платформа повторит письмо, и повтор поставит разбор",
            what,
            reply_id,
            exc,
        )
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return (
            f"Ответ №{reply_id} сохранён, но {what} не поставлен: очередь недоступна. "
            "Повторите доставку — разбор встанет при повторе"
        )
    return None


def _enqueue_once(queue: Callable[[], Queue], job: str, reply_id: int, job_id: str) -> None:
    """Постановка под номером задачи — синхронным клиентом, в пуле потоков (`_queue`)."""
    queue().enqueue(job, reply_id, job_id=job_id, unique=True, **with_retries())


async def _letter_from(request: Request, response: Response) -> Incoming | Taken:
    """Письмо из тела запроса — или отказ, если читать нечего."""
    body = await body_within(request, MAX_REQUEST_BYTES)
    if body is None:
        return _too_large(response, request.headers.get("content-length"))
    try:
        form = read_form(body, request.headers.get("content-type", ""))
    except FormError as exc:
        # Не форма — второй раз придёт то же самое: повтор не поможет.
        logger.warning("приём: %s (%s байт)", exc, len(body))
        return Taken(accepted=False, reason=str(exc))
    return incoming_from(form)


@router.post(
    "/replies",
    response_model=Taken,
    summary="Входящий ответ от почтовой платформы",
    include_in_schema=True,
)
async def take_reply(
    request: Request,
    response: Response,
    secret: str | None = Header(default=None, alias="X-Inbound-Secret"),
    authorization: str | None = Header(default=None),
    session: AsyncSession = Depends(db_session),
) -> Taken:
    """Принять одно входящее письмо."""
    client = request.client.host if request.client else "неизвестно"
    try:
        # Частота — первой: неверный секрет тоже считается, иначе перебор шёл бы мимо счётчика.
        _check_rate(client)
        _check_secret(given_secret(secret, authorization))
    except InboundRefusedError as exc:
        # Отказ в доступе — это не «повторите», это «не ходите сюда».
        logger.warning("приём: отказано %s — %s", client, exc)
        response.status_code = status.HTTP_403_FORBIDDEN
        return Taken(accepted=False, reason=str(exc))

    incoming = await _letter_from(request, response)
    if isinstance(incoming, Taken):
        return incoming

    if not incoming.from_email:
        # Письмо без отправителя разобрать нельзя, но и повторять его
        # платформе незачем: второй раз придёт то же самое.
        logger.warning("приём: письмо без отправителя, тема «%s»", incoming.subject[:80])
        return Taken(accepted=False, reason="В письме нет отправителя")

    outcome = await Inbox(session, lookups=SENDER_LOOKUPS).accept(incoming)
    await session.commit()

    refused = await _queue_parse(outcome.to_parse, incoming.message_id, response)
    refused = await _queue_sales(outcome.to_sales, incoming.message_id, response) or refused

    logger.info(
        "приём: письмо от %s — %s",
        masked_for_log(incoming.from_email),
        outcome.as_report,
    )
    return Taken(
        accepted=not outcome.duplicate,
        reply_id=outcome.reply_id,
        kind=outcome.kind.value if outcome.kind else None,
        bound=outcome.bound,
        way=None if outcome.duplicate else outcome.way.value,
        duplicate=outcome.duplicate,
        needs_review=outcome.needs_review,
        reason=refused or outcome.review_reason,
    )


#: Потолок на текст письма живёт в ядре и здесь только упоминается:
#: два разных потолка на одно и то же расходятся при первой правке.
TEXT_LIMIT = MAX_BODY_CHARS
