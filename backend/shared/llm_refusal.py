"""Отказы модели: виды, слова оператору и разбор ответа провайдера (вынесено из `llm.py`
28.11.2026 — предел длины файла; имена `llm` отдаёт по-прежнему).

Здесь — что значит ответ без тела удачи: повторять ли (`Refusal.permanent`), что сказать человеку
(`words_of`, `NO_CREDITS_WORDS`), мог ли провайдер взять деньги без счёта (`paid`) и был ли запрос
вообще (`unusable_key`, `unreached`). Сам вызов, резерв и повторы — в `llm.py`.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

import httpx

from backend.shared.net.retry import maybe_delivered, reason_of, unsent

logger = logging.getLogger(__name__)

#: Отказы до работы модели — заведомо бесплатные (`paid`): запрос, ключ, права, адрес,
#: «нет кредитов», размер, частота, перегрузка. Всё прочее, включая незнакомый код, — оценка:
#: переучёт только раньше остановит работу, а недоучёт пропустит трату мимо потолка.
FREE_STATUSES = frozenset({400, 401, 402, 403, 404, 413, 422, 429, 503})

#: Статусы, на которых повтор бессмысленен: ключ, права или сама форма
#: запроса. Разделение то же, что у клиента Ahrefs, и по той же причине —
#: «повторить позже» на протухшем ключе это вечный цикл с бодрым текстом.
PERMANENT_STATUSES = frozenset({400, 401, 403, 404, 422})
#: Ключ не принят: неверный, отозван или без прав на модель.
KEY_STATUSES = frozenset({401, 403})
#: «Нет кредитов» в теле отказа (`error.type`, `error.code`). Ответ OpenAI: 429,
#: `type: insufficient_quota`, `code: credit_balance_exhausted`; прежде — `insufficient_quota`
#: в обоих.
NO_CREDITS_MARKS = frozenset({"insufficient_quota", "credit_balance_exhausted"})
#: «Нет кредитов» и словами отказа — если признака в теле нет (разбор: какими признаками
#: пришёл 429 «You have no credits remaining…», журнал не сохранил). Без «billing»: им кончается и
#: 429 частоты бесплатной учётки; слова частоты (`RATE_WORDS`) перевешивают.
NO_CREDITS_PHRASES = ("no credits", "credit balance", "exceeded your current quota")
RATE_WORDS = "rate limit"
#: 403 «страна запроса не обслуживается» (`error.code` или `error.type`): ключ годен, а модель отсюда
#: недоступна — это не «ключ не принят», а «модель не ответила» с причиной (`words_of`).
REGION_MARK = "unsupported_country_region_territory"

#: Слова оператору (слово владельца 20.10.2026): нет кредитов — ими же и `str()` такого отказа на
#: любом экране (заметка разбора, черновик агента, «Написать заново»); подробности провайдера — в
#: журнале (`post_chat`). Два других — почему прогон не начат (`words_of`).
NO_CREDITS_WORDS = "у модели нет кредитов — пополните счёт OpenAI"
KEY_WORDS = "ключ модели не принят — проверьте ключ"
SILENT_WORDS = "модель не ответила ({why}) — проверить счёт нельзя, прогон не начат"


class RefusalKind(StrEnum):
    NETWORK = "сеть"  # до провайдера не дошли: соединения не было
    LOST = "ответ потерян"  # запрос мог дойти и быть оплачен, а ответа нет
    LEDGER = "учёт"  # резерв расхода не записан — вызов не сделан
    REFUSED = "отказ"  # провайдер ответил и отказал
    FORMAT = "формат"  # ответил, но разобрать нечего
    LOCAL = "запрос"  # запрос не собран у нас: ключ или заголовок
    NO_CREDITS = "нет кредитов"  # на счету ключа нет денег: пополнить может только человек


@dataclass(frozen=True, slots=True)
class Refusal:
    """Почему вызов не удался. Отдаётся вызывающему наравне с ответом.

    `permanent` — это не «серьёзность», а указание, что делать: повтор
    не поможет, чинить надо ключ, права или запрос. `status` — код ответа
    провайдера, если он ответил, `marks` — признаки из тела отказа (`error.type`,
    `error.code`): по ним «ключ не принят» (`words_of`). `tokens` — оценка худшего
    случая (`worst_tokens`), если резерв вызова оставлен в расходе оценкой (`paid`);
    у бесплатного отказа — ноль.
    """

    kind: RefusalKind
    detail: str
    permanent: bool
    status: int | None = None
    marks: frozenset[str] = frozenset()
    tokens: int = 0

    @property
    def no_credits(self) -> bool:
        """Нет кредитов: проход встаёт, а не зовёт модель вхолостую (слово владельца 20.10.2026)."""
        return self.kind is RefusalKind.NO_CREDITS

    @property
    def lost(self) -> bool:
        """Ответ потерян: запрос мог дойти и быть оплачен (`unreached`)."""
        return self.kind is RefusalKind.LOST

    def __str__(self) -> str:
        if self.no_credits:
            return NO_CREDITS_WORDS  # что делать — словами; ответ провайдера — в журнале
        what = "чинить" if self.permanent else "можно повторить"
        if self.lost:
            what = f"запрос мог быть оплачен, поэтому не повторён; {what}"
        return f"модель, {self.kind} ({what}): {self.detail}"


def _error_of(response: httpx.Response) -> dict[str, Any]:
    """Объект `error` тела отказа; тело не JSON или объекта нет — пусто."""
    try:
        body = response.json()
    except ValueError:
        # Не JSON — законный случай для страницы прокси или шлюза.
        # Тело всё равно уедет в ноту целиком, но молчать о разборе нельзя.
        logger.debug("отказ провайдера пришёл не в JSON, берём тело как есть")
        return {}
    error = body.get("error") if isinstance(body, dict) else None
    return error if isinstance(error, dict) else {}


def message_of(response: httpx.Response) -> str:
    """Внятная фраза провайдера, если она есть, иначе сырое тело."""
    message = _error_of(response).get("message")
    return str(message)[:300] if message else response.text[:300]


def marks_of(response: httpx.Response) -> frozenset[str]:
    """Признаки отказа из тела (`error.type`, `error.code`); тела или их нет — пусто."""
    error = _error_of(response)
    return frozenset(str(error[field]) for field in ("type", "code") if error.get(field))


def no_credits(response: httpx.Response) -> bool:
    """На счету ключа нет денег: 402 — у любого провайдера; 429 — с признаком в теле
    (`NO_CREDITS_MARKS`) или словами (`NO_CREDITS_PHRASES`) без слов частоты: частота проходит
    сама, пустой счёт — нет."""
    if response.status_code == 402:
        return True
    if response.status_code != 429:
        return False
    if marks_of(response) & NO_CREDITS_MARKS:
        return True
    words = message_of(response).lower()
    return RATE_WORDS not in words and any(phrase in words for phrase in NO_CREDITS_PHRASES)


def paid(answer: dict[str, Any] | Refusal) -> bool:
    """Мог ли провайдер взять деньги за вызов, счёта которого у нас нет: тогда резерв остаётся
    оценкой (`llm_spend.keep`). Ответ пришёл — нет: счёт пишет вызывающий по `tokens_of`. Запрос
    не собран, соединения не было, нет кредитов, отказ до работы модели (`FREE_STATUSES`) — нет.
    Отказ «упёрлась в потолок вывода» — да: модель отработала до потолка. Ответ потерян, 5xx,
    незнакомый код, неразборчивое тело удачного ответа — да."""
    if not isinstance(answer, Refusal):
        return False
    if answer.kind in (RefusalKind.LOCAL, RefusalKind.NETWORK, RefusalKind.NO_CREDITS):
        return False
    if answer.kind is RefusalKind.REFUSED:
        return answer.status not in FREE_STATUSES or out_of_room(answer)
    return True


def unusable_key(api_key: str, topic: str) -> Refusal | None:
    """Ключ, с которым запрос не собрать. `None` — ключ годится для заголовка."""
    if not api_key.strip():
        # Пустой ключ — не сбой связи, и повтор его не починит. Без этой
        # проверки httpx не собирает заголовок `Bearer ` и роняет
        # LocalProtocolError — наследника HTTPError, то есть «сеть, можно
        # повторить». 24.09.2026 судья на сервере без ключа так записал
        # домены одного из прогонов: отказ звал повторять, а чинить надо было
        # настройку.
        detail = "LLM_API_KEY не задан — впишите ключ модели в .env"
    elif not api_key.isascii():
        # Ключ едет в HTTP-заголовке, а заголовки только ASCII. Без этой
        # проверки httpx роняет UnicodeEncodeError мимо всей обработки
        # отказов: вызывающий получает трассировку, которая не называет
        # ни ключ, ни что делать. Тот же класс, что у секрета приёма —
        # он тоже едет заголовком и тоже обязан быть латиницей.
        detail = "ключ модели содержит не-ASCII символы — заголовок с ним не собрать"
    else:
        return None
    logger.error("%s: %s", topic, detail)
    return Refusal(RefusalKind.LOCAL, detail, permanent=True)


def unreached(exc: httpx.HTTPError) -> Refusal:
    """Ответа нет — по тому, мог ли запрос дойти (`net.retry`):

    - не собран у нас (`unsent`) — `LOCAL`, навсегда: повтор соберёт его так же (пробел или
      перевод строки в ключе, битый заголовок);
    - соединение было, ответа нет (`maybe_delivered`: таймаут чтения, обрыв посреди ответа) —
      `LOST`: запрос мог дойти и быть оплачен, поэтому не повторён, а резерв вызова остаётся
      оценкой (`post_chat`, `paid`);
    - соединения не было — `NETWORK`: до провайдера не дошли, и все попытки уже сделаны.

    Текст отказа — без заголовков: в них ключ модели (`net.retry.reason_of`)."""
    if unsent(exc):
        return Refusal(RefusalKind.LOCAL, reason_of(exc), permanent=True)
    if maybe_delivered(exc):
        return Refusal(RefusalKind.LOST, reason_of(exc), permanent=False)
    return Refusal(RefusalKind.NETWORK, reason_of(exc), permanent=False)


#: Отказ «модель упёрлась в наш потолок вывода»: она отвечала — ключ принят, счёт жив (`probe`).
#: Только эти слова: 400 «Unsupported parameter: 'max_tokens'» — запрос, который модель не приняла,
#: и судья с тем же запросом не ответил бы тоже.
OUTPUT_LIMIT_MARK = "output limit was reached"


def out_of_room(refusal: Refusal) -> bool:
    """Модель отвечала, пока не кончился потолок вывода запроса (`OUTPUT_LIMIT_MARK`)."""
    return refusal.status == 400 and OUTPUT_LIMIT_MARK in refusal.detail.lower()


def words_of(refusal: Refusal) -> str:
    """Почему прогон не начат — словами оператору: нет кредитов, ключ не принят (`KEY_STATUSES`,
    ключ не собрать в заголовок) или модель не ответила — с причиной. 403 из-за страны запроса
    (`REGION_MARK`) — не ключ: ключ годен, модель отсюда недоступна."""
    if refusal.kind is RefusalKind.NO_CREDITS:
        return NO_CREDITS_WORDS
    key_refused = refusal.status in KEY_STATUSES and REGION_MARK not in refusal.marks
    if refusal.kind is RefusalKind.LOCAL or key_refused:
        return KEY_WORDS
    return SILENT_WORDS.format(why=refusal.detail[:200])
