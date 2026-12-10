"""Повторы и ограничитель частоты — одни на все внешние сервисы.

Требование говорит «своя очередь на каждый внешний сервис с
ограничителем скорости и повторами с нарастающей паузой, `Retry-After`
соблюдается». До этого модуля так было устроено только у Ahrefs:
источник выдачи и модель ходили без единого повтора, и один таймаут
посреди прогона оставлял ключи без выдачи молча.

**Ограничитель тот же, что у Ahrefs**, вынесенный, а не переписанный:
две копии оконного счётчика разъезжаются на первой правке окна, и тише
всех расходится та, которую реже зовут.

**Повторяется не всё.** Отказ «неверный ключ» повтором не лечится,
и повторять его — значит втрое дольше идти к тому же ответу. Повторяем
то, что бывает временным: перегрузку, обрыв, частоту. Сервис, у которого один
код значит разное, решает сам, временный ли ответ (`retry_when`): у Hunter 429 —
и частота, и закрытая учётка, и вторую повторять незачем.

**Ошибку связи после возможной доставки по умолчанию не повторяем** (`retry_error`, слово
владельца 30.11.2026). Таймаут чтения и обрыв посреди ответа случаются, когда запрос уже мог
дойти: платный вызов, повторённый вслепую, платится дважды, а цена первой попытки нигде не
записана. Умолчание — `unpaid`: повтор, только когда соединения не было (`NO_CONNECTION`),
остальное поднимается сразу, и решает вызывающий — так давно у Ahrefs (`ahrefs/client._lost`).
Повтор, который ничего не стоит и ничего не задвоит (чтение готового результата), клиент
называет явно — `resendable`. Умолчание безопасное нарочно: новый платный клиент не может
забыть его передать.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Final, TypedDict

import httpx

logger = logging.getLogger(__name__)

#: Пауза вынесена отдельным именем, чтобы тест гасил её здесь, а не у всего
#: процесса. `monkeypatch` по `retry.asyncio.sleep` правит сам модуль
#: `asyncio` — то есть молча ускоряет любой другой сон в проекте, включая
#: ограничитель обхода на домен и опрос отложенной выдачи. Поймано ровно
#: так: тест паузы обхода видел ноль секунд вместо пятидесяти миллисекунд.
_sleep = asyncio.sleep

#: Коды, которые проходят сами: перегрузка, обрыв у посредника, частота.
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})

#: Потолок ожидания между попытками. `Retry-After` бывает в минутах,
#: и слепо ему подчиняться значит уснуть на полчаса внутри прогона.
MAX_DELAY_SEC = 30.0

#: Соединения не было: запрос точно не ушёл, и повтор его не оплатит и не задвоит. Остальные
#: сбои связи случаются, когда запрос уже мог дойти, — там решает тот, кто платит за вызов.
NO_CONNECTION = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)


@dataclass(slots=True)
class RateLimiter:
    """Не больше N запросов в минуту.

    Скользящего окна достаточно: очередь у нас одна, и точность
    до десятых долей секунды не нужна. Важно лишь не влететь в 429.
    """

    per_minute: int
    _times: list[float] = field(default_factory=list)
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def acquire(self) -> None:
        async with self._lock:
            while True:
                now = time.monotonic()
                self._times = [t for t in self._times if now - t < 60.0]
                if len(self._times) < self.per_minute:
                    self._times.append(now)
                    return
                await _sleep(60.0 - (now - self._times[0]) + 0.01)


def delay_for(attempt: int, response: httpx.Response | None = None) -> float:
    """Сколько ждать перед повтором.

    `Retry-After` провайдера уважаем, но не безоговорочно: значение
    бывает в минутах, а прогон ждёт. Разброс в конце — чтобы два
    процесса, начавшие ждать одновременно, не пришли обратно
    в одну и ту же секунду.
    """
    base = min(MAX_DELAY_SEC, 2.0**attempt)
    if response is not None:
        raw = response.headers.get("Retry-After")
        if raw and raw.strip().isdigit():
            base = min(MAX_DELAY_SEC, float(raw.strip()))
    return base + random.uniform(0, 0.5)  # noqa: S311 — разброс, а не криптография


#: Ответы, на которых провайдер работу заведомо не начинал, — частота и перегрузка: повтор
#: платного вызова их не задвоит (`unstarted`). 500, 502 и 504 сюда не входят: их отдаёт и шлюз,
#: когда запрос уже выполнен и оплачен (слово владельца 30.11.2026, шапка модуля).
UNSTARTED_STATUSES = frozenset({429, 503})


def temporary(response: httpx.Response) -> bool:
    """Ответ проходит сам — по коду (`RETRY_STATUSES`): умолчание `with_retries`, годится там,
    где повтор ничего не стоит; платному вызову — `unstarted`."""
    return response.status_code in RETRY_STATUSES


def unstarted(response: httpx.Response) -> bool:
    """Повторять ли ответ платного вызова: провайдер работу заведомо не начинал
    (`UNSTARTED_STATUSES`). 5xx шлюза — нет: запрос мог быть выполнен и оплачен."""
    return response.status_code in UNSTARTED_STATUSES


def unsent(exc: httpx.HTTPError) -> bool:
    """Запрос не собран у нас — до сети он не дошёл, и повтор соберёт его так же."""
    return isinstance(exc, httpx.LocalProtocolError)


def resendable(exc: httpx.HTTPError) -> bool:
    """Повторить любую ошибку связи, кроме несобранного запроса, — только явно, где повтор ничего
    не стоит и ничего не задвоит (чтение готового результата). Умолчание — `unpaid`."""
    return not unsent(exc)


def unpaid(exc: httpx.HTTPError) -> bool:
    """Умолчание `with_retries`: повтор, только когда соединения не было (`NO_CONNECTION`) —
    запрос точно не ушёл, и повтор его не оплатит и не задвоит. Таймаут чтения и обрыв посреди
    ответа — нет: запрос мог дойти и быть оплачен."""
    return isinstance(exc, NO_CONNECTION)


def maybe_delivered(exc: httpx.HTTPError) -> bool:
    """Запрос мог дойти до провайдера: соединение было, а ответа нет — таймаут чтения, обрыв
    посреди ответа, сбой записи тела. Не про несобранный запрос: тот до сети не дошёл."""
    return not unpaid(exc) and not unsent(exc)


class Rules(TypedDict):
    """Правила повтора вызова для `with_retries`: какой ответ и какую ошибку связи повторять."""

    retry_when: Callable[[httpx.Response], bool]
    retry_error: Callable[[httpx.HTTPError], bool]


#: Чтение готового результата: ничего не стоит и ничего не задвоит — повтор на любой временный сбой.
READ: Final[Rules] = {"retry_when": temporary, "retry_error": resendable}
#: Платный вызов: повтор, только когда провайдер работу заведомо не начинал (шапка модуля).
PAID: Final[Rules] = {"retry_when": unstarted, "retry_error": unpaid}


def link_words(exc: httpx.HTTPError) -> str:
    """Что случилось со связью — словами отказа: соединения не было — «сеть до провайдера не
    дошла»; соединение было, а ответа нет (`maybe_delivered`) — запрос мог дойти, и сказать
    «не дошла» было бы неправдой."""
    if maybe_delivered(exc):
        return "ответ провайдера не пришёл, запрос мог дойти"
    return "сеть до провайдера не дошла"


def reason_of(exc: httpx.HTTPError) -> str:
    """Ошибка связи словами — для отказа и журнала, без заголовков запроса.

    У несобранного запроса текст исключения несёт значение заголовка целиком,
    а в заголовке — ключ провайдера: «Illegal header value b'Bearer …'».
    Такой текст не должен попасть ни в журнал, ни в отказ на экране, ни в
    цепочку причин — вызывающий поднимает свою ошибку `from None`.
    """
    if unsent(exc):
        return (
            "запрос не собран: в заголовке недопустимый символ — чаще всего пробел "
            "или перевод строки в ключе провайдера"
        )
    return repr(exc)


def _last_try(
    exc: httpx.HTTPError,
    attempt: int,
    attempts: int,
    retry_error: Callable[[httpx.HTTPError], bool],
) -> bool:
    """Дальше не повторяем: попытки кончились — или ошибку повторять нельзя (`retry_error`).
    Несобранный запрос не повторяется ни при каком `retry_error`: до сети он не дошёл, повтор
    соберёт его так же, и ждать между попытками нечего (пустой ключ даёт заголовок `Bearer `)."""
    return attempt == attempts - 1 or unsent(exc) or not retry_error(exc)


async def with_retries(
    call: Callable[[], Awaitable[httpx.Response]],
    *,
    attempts: int,
    topic: str,
    limiter: RateLimiter | None = None,
    retry_when: Callable[[httpx.Response], bool] = temporary,
    retry_error: Callable[[httpx.HTTPError], bool] = unpaid,
) -> httpx.Response:
    """Позвать с повторами. Последний ответ отдаётся как есть.

    Разбирать ответ — дело вызывающего: здесь знают только про то,
    что бывает временным, и ничего про смысл ответа. `retry_when` — временный
    ли ответ; умолчание — по коду, свой — у сервиса, чей код многозначен.
    `retry_error` — повторять ли ошибку связи; умолчание — только когда соединения не было
    (`unpaid`), бесплатный повтор — явно `resendable` (шапка модуля). Не повторённая
    поднимается как есть.
    """
    last: httpx.Response | None = None
    for attempt in range(attempts):
        if limiter is not None:
            await limiter.acquire()
        try:
            last = await call()
        except httpx.HTTPError as exc:
            if _last_try(exc, attempt, attempts, retry_error):
                raise
            pause = delay_for(attempt)
            logger.warning(
                "%s: связь оборвалась (%r), повтор через %.1f с (%s из %s)",
                topic,
                exc,
                pause,
                attempt + 1,
                attempts,
            )
            await _sleep(pause)
            continue

        if not retry_when(last) or attempt == attempts - 1:
            return last

        pause = delay_for(attempt, last)
        logger.warning(
            "%s: провайдер ответил %s, повтор через %.1f с (%s из %s)",
            topic,
            last.status_code,
            pause,
            attempt + 1,
            attempts,
        )
        await _sleep(pause)

    # Недостижимо: последняя попытка либо вернула ответ, либо подняла
    # исключение. Строка нужна типизатору и тому, кто правит цикл.
    raise RuntimeError(f"{topic}: повторы кончились без ответа")
