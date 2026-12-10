"""Ступень 3: платный сервис поиска адресов.

Единственная ступень, которая стоит денег, поэтому она последняя и видит
только остаток доменов. Замер: свой парсинг снимает с неё заметную долю
обращений (okf/contact-ladder.md).

Ключ может быть общим с соседней системой — так же, как ключ Ahrefs.
Поэтому **остаток спрашивается у провайдера бесплатным эндпоинтом, а не
считается по своей таблице**: своя таблица знает только наши траты.

Исходы отказа различаются намеренно. «Квота кончилась» и «адреса нет» —
разные вещи: слив первое во второе, мы навсегда похоронили бы домены,
по которым просто не дошли руки заплатить.

**Частоту сервис отпускает сам — повтор короткий** (сверка ТЗ 12.10.2026). Запрос идёт
общей обёрткой повторов (`shared/net/retry.with_retries`), как у остальных провайдеров:
две попытки сверх первой, пауза по `Retry-After` провайдера, не дольше общего потолка.
До сверки первый же 429 делал домен «недоспрошенным», и следующие домены прохода били
в тот же лимит. Повторяется только частота и перегрузка — маркер решает раньше кода
(`transient`): закрытая учётка и квота приезжают тем же 429, и повтор их не лечит.
Не отпустило — `ProviderRateLimitError`, и проход встаёт (`ladder.py`, `search.py`).

**Учётка — целиком** (`HunterProvider.account`, 02.11.2026): тот же бесплатный `/account` отдаёт
тариф, дату сброса и счётчики. Разбор строгий (`parse_account`): чужое поле, пришедшее не числом,
— громкий отказ, а не «остаток ноль». По документации Hunter `requests.credits` есть только у
учётки с одним общим счётом: тогда поиск стоит кредит, проверка адреса — половину, а `searches` и
`verifications` — тот же счёт в других единицах, и смотреть надо на него (`credits.remaining`).
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any, ClassVar, Protocol, runtime_checkable

import httpx

from backend.config import contacts as cfg
from backend.features.contacts.quality import Candidate
from backend.features.core.domain import ContactSource, ContactStatus
from backend.shared.net.retry import (
    link_words,
    maybe_delivered,
    reason_of,
    unsent,
    unstarted,
    with_retries,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class PaidUnavailable:
    """Платная ступень есть, но в этом проходе не спросит — и почему (`search.paid_step`):

    - квота кончилась — `no_quota`; остаток не узнать (сеть, 5xx) — `error`: домен
      «недоспрошен», повтор по сроку очереди (у доноров и рекламодателей — через сутки,
      `attempts.PAID_RETRY_DELAY`);
    - ключ не принят (401) или учётку закрыли — до прохода или посреди него — `paid_off`,
      «не спросили», с причиной «ключ не принят» или «учётка закрыта»
      (`ProviderBlockedError.why`). Общая очередь берёт такие домены снова через сутки,
      если платный поиск включён: ключ сменят или учётку откроют — их и спросят (решение
      продаж 20.10.2026). До него исход был `blocked` на срок годности;
    - проход вызван без платной (`no_paid`) — тоже `paid_off`.

    Не то же, что «ступени нет»: без ключа или с выключенным флагом платного поиска
    доноров (решение Anthony 12.10.2026) лестница честно отдаёт «адреса нет» — это
    рабочий режим. `reason` — словами, для отчёта прохода.
    """

    status: ContactStatus
    reason: str


BASE_URL = "https://api.hunter.io/v2"

#: Попыток на запрос: первая и два коротких повтора частоты или перегрузки.
ATTEMPTS = 3

#: Маркер частоты — единственный отказ с маркером, который повтор лечит.
_RATE_MARKER = "too_many_requests"

#: Почему сервис не пускает учётку — коротко, для отчёта прохода (`PaidUnavailable.reason`).
KEY_REFUSED = "ключ не принят"
ACCOUNT_CLOSED = "учётка закрыта"


class ProviderError(RuntimeError):
    """Сервис не ответил или ответил непонятным. Домен можно повторить."""


class ProviderLostError(ProviderError):
    """Ответ на платный поиск потерян после возможной доставки (обрыв, таймаут чтения): сервис
    мог списать кредит, а ответа нет. Не отказ сервиса — ступень считает запрос оплаченным, и
    расход пишет его оценкой (`search._record_paid`, 30.11.2026). Без повтора: он купил бы снова."""


class ProviderQuotaError(ProviderError):
    """Платная квота исчерпана. Домен ждёт следующего месяца, а не отказа."""


class ProviderRateLimitError(ProviderError):
    """Частота превышена. Повторить позже."""


class ProviderBlockedError(ProviderError):
    """Учётку закрыли. Повтор того же запроса не поможет — идти в кабинет
    провайдера. Отдельно от квоты намеренно: «кончились запросы» и «нас
    закрыли» ведут человека к разным действиям. Для поиска адреса — «не
    спросили» до конца прохода (`provider_step.ProviderStep._close`)."""

    #: Коротко — для отчёта прохода (`PaidUnavailable.reason`).
    why: ClassVar[str] = ACCOUNT_CLOSED


class ProviderKeyRefusedError(ProviderBlockedError):
    """Ключ не принят (HTTP 401): как закрытая учётка, только чинить — ключ."""

    why: ClassVar[str] = KEY_REFUSED


class ProviderDomainRefusedError(ProviderError):
    """Провайдер не работает с этим доменом: владелец домена попросил его не
    обрабатывать адреса (`blacklisted_domain`). Это ответ про домен, а не сбой
    сервиса: повтор через день и через неделю спросил бы то же самое. Для поиска
    адреса — «у платной ступени адресов нет», и учётка тут ни при чём."""


@dataclass(frozen=True, slots=True)
class Quota:
    """Остаток платных запросов по данным самого провайдера."""

    used: int
    available: int

    @property
    def left(self) -> int:
        return max(self.available - self.used, 0)


@dataclass(frozen=True, slots=True)
class AccountCounter:
    """Счётчик учётки за её цикл: выбрано, всего и сколько осталось — числами Hunter. Дробный у
    кредитов: проверка адреса стоит половину. «Всего» включает докупленные пакеты, поэтому
    остаток берётся готовым, а не считается вычитанием."""

    used: Decimal
    available: Decimal
    remaining: Decimal

    @property
    def used_percent(self) -> int:
        """Выбрано от всего — целыми процентами вниз: то же округление, что у капа Ahrefs. Всего
        ноль — считать не от чего, а брать нечего: выбрано всё."""
        if self.available <= 0:
            return 100
        return min(100, max(0, int((self.available - self.remaining) * 100 // self.available)))


@dataclass(frozen=True, slots=True)
class HunterAccount:
    """Учётка Hunter на минуту ответа. `credits` — общий счёт; `None` — у тарифа его нет, и поиск
    с проверкой считаются каждый своим счётчиком."""

    plan: str
    reset_on: date
    credits: AccountCounter | None
    searches: AccountCounter
    verifications: AccountCounter


@runtime_checkable
class ContactProvider(Protocol):
    """Платный источник адресов. За интерфейсом, чтобы смена тарифа или
    провайдера не переписывала лестницу."""

    name: str

    async def quota(self) -> Quota:
        """Остаток. Бесплатный вызов — спрашивается перед прогоном."""
        ...

    async def find_emails(self, host: str) -> list[Candidate]:
        """Адреса по домену. Пустой список — законный исход."""
        ...


#: Маркер провайдера → чем это для нас является. Маркер разбирается ДО кода
#: ответа, потому что один код значит у Hunter разное: `restricted_account`
#: приезжает с HTTP 429, то есть неотличим от «слишком часто», если смотреть
#: только на число. Замер 22.09.2026 поймал это живьём — закрытая учётка
#: раз за разом называлась превышенной частотой, и лестница
#: повторяла бы ступень вечно.
_MARKERS: dict[str, tuple[type[ProviderError], str]] = {
    "restricted_account": (
        ProviderBlockedError,
        "учётка закрыта провайдером: {details} — квота тут ни при чём, "
        "зайти в кабинет и разобраться",
    ),
    "usage_exceeded": (ProviderQuotaError, "квота исчерпана: {details}"),
    _RATE_MARKER: (ProviderRateLimitError, "частота превышена: {details}"),
    # Живой отказ 14.10.2026 (400, проверка адреса у сбора продаж): до этой строки
    # маркер был незнакомым, исход — «сбой», и домен повторялся каждым проходом.
    "blacklisted_domain": (
        ProviderDomainRefusedError,
        "провайдер не работает с доменом: {details} — владелец домена запретил обработку адресов",
    ),
}


def _error_id(body: dict[str, Any]) -> tuple[str, str]:
    """Маркер и текст ошибки провайдера. Маркер стабилен, текст — для лога."""
    errors = body.get("errors")
    first = errors[0] if isinstance(errors, list) and errors else {}
    if not isinstance(first, dict):
        return "", str(first)
    return str(first.get("id") or "").strip(), str(first.get("details") or "")


#: Маркеры отказа, которые повтор не лечит: закрытая учётка, кончившаяся квота
#: и домен, с которым провайдер не работает.
PERMANENT_MARKERS = frozenset({"restricted_account", "usage_exceeded", "blacklisted_domain"})


def transient(response: httpx.Response) -> bool:
    """Повторять ли ответ Hunter: частота и перегрузка проходят сами, прочее — нет.

    Маркер раньше кода, как у разбора отказа (`_raise_refusal`): закрытая учётка и кончившаяся
    квота повтором не лечатся, частота — лечится, незнакомый маркер на 429 частотой не
    считается. Остальное судит код по правилу платного вызова (`net.retry.unstarted`, слово
    владельца 30.11.2026): повтор — только частота и перегрузка (429, 503); 500, 502 и 504 —
    нет: вызов платный (поиск, проверка), а списывает ли Hunter кредит за ответ 5xx, его
    документация не говорит — шлюз мог ответить после выполненного запроса. Публичная —
    проверка адресов продаж повторяет тем же правилом (`with_retries(retry_when=transient)`)."""
    if response.status_code < 400:
        return False
    try:
        body = response.json()
    except ValueError:
        # Не JSON (заглушка прокси) — маркера нет, судит код; разбор ниже назовёт формат.
        logger.info("платный сервис: ответ %s не JSON — повтор решает код", response.status_code)
        return unstarted(response)
    marker = _error_id(body)[0] if isinstance(body, dict) else ""
    if marker in PERMANENT_MARKERS:
        return False
    if marker == _RATE_MARKER:
        return True
    # Незнакомый маркер на 429 за частоту не выдаём: так пряталась закрытая учётка (22.09.2026).
    if marker and response.status_code == 429:
        return False
    return unstarted(response)


def _raise_refusal(body: dict[str, Any], status: int) -> None:
    """Назвать отказ провайдера своим именем. Всегда бросает.

    Вынесено из `_call`, чтобы разбор отказов читался и правился отдельно
    от разговора по сети: маркеров у провайдера прибавляется, а транспорт
    не меняется годами.
    """
    marker, details = _error_id(body)
    if known := _MARKERS.get(marker):
        kind, template = known
        raise kind(template.format(details=details))
    if not marker:
        # Маркера нет — судим по коду, как раньше. Это запасной путь:
        # у кода смысл однозначен только пока провайдер не завёл маркер.
        if status == 403:
            raise ProviderQuotaError(f"квота исчерпана: {details}")
        if status == 429:
            raise ProviderRateLimitError(f"частота превышена: {details}")
    # Незнакомый маркер не подводится под «повторить позже»: именно так
    # закрытая учётка и выглядела временной заминкой.
    raise ProviderError(f"провайдер отказал ({status}, {marker}): {details}")


def _number(block: dict[str, Any], name: str) -> Decimal:
    """Число счётчика. Строкой, «да/нет» и бесконечностью оно быть не должно: такой ответ — смена
    формата, и остаток из него не вычитают."""
    value = block.get(name)
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        raise ProviderError(f"счётчик учётки пришёл не числом ({name}): {block!r}")
    return Decimal(str(value))


def _counter(requests: dict[str, Any], name: str) -> AccountCounter:
    block = requests.get(name)
    if not isinstance(block, dict):
        raise ProviderError(f"в ответе учётки нет счётчика {name} — формат поменялся")
    return AccountCounter(
        used=_number(block, "used"),
        available=_number(block, "available"),
        remaining=_number(block, "remaining"),
    )


def parse_account(data: dict[str, Any]) -> HunterAccount:
    """Учётка из `data` ответа `/account`. Непонятое — `ProviderError` с тем, что пришло: имя и
    почта владельца в сообщение не попадают, текст берётся только из разобранных полей."""
    plan = data.get("plan_name")
    if not isinstance(plan, str) or not plan.strip():
        raise ProviderError(f"в ответе учётки нет имени тарифа: {plan!r}")
    reset = data.get("reset_date")
    try:
        reset_on = date.fromisoformat(reset) if isinstance(reset, str) else None
    except ValueError as exc:
        raise ProviderError(f"дата сброса учётки не разобрана: {reset!r}") from exc
    if reset_on is None:
        raise ProviderError(f"в ответе учётки нет даты сброса: {reset!r}")
    requests = data.get("requests")
    if not isinstance(requests, dict):
        raise ProviderError("в ответе учётки нет блока счётчиков — формат поменялся")
    return HunterAccount(
        plan=plan.strip(),
        reset_on=reset_on,
        # Общий счёт — только у учётки с одним счётом: его отсутствие не отказ.
        credits=_counter(requests, "credits") if "credits" in requests else None,
        searches=_counter(requests, "searches"),
        verifications=_counter(requests, "verifications"),
    )


def _verification(block: Any) -> tuple[str, date] | None:
    """Проверка адреса, которую Hunter сделал сам и отдал вместе с адресом поиска: слово и
    день. Блока нет, он пуст или дата не разобрана — проверки нет: адрес спросят перед письмом."""
    if not isinstance(block, dict):
        return None
    status, on = block.get("status"), block.get("date")
    if not isinstance(status, str) or not isinstance(on, str):
        return None
    try:
        return status.strip().lower(), date.fromisoformat(on[:10])
    except ValueError:
        # Не отказ поиска: адрес берём, а проверку спросим перед письмом сами.
        logger.info("платный сервис: день проверки адреса не разобран (%r)", on)
        return None


class HunterProvider:
    """Hunter.io. Разбор ответа защитный: чужой формат однажды поменяется,
    и молчать об этом нельзя."""

    name = "hunter"

    def __init__(self, client: httpx.AsyncClient, *, api_key: str | None = None) -> None:
        self._client = client
        self._api_key = api_key if api_key is not None else cfg.HUNTER_API_KEY

    async def _call(
        self, path: str, params: dict[str, Any], *, paid: bool = False
    ) -> dict[str, Any]:
        if not self._api_key:
            raise ProviderError(
                "ключ платного сервиса не задан — заполнить CONTACTS_HUNTER_API_KEY "
                "или убрать ступень 3 из лестницы"
            )
        try:
            # Ключ идёт ЗАГОЛОВКОМ, а не параметром адреса. В адресе он утекал бы
            # трижды: в журналы прокси, в историю запросов и в текст ошибки —
            # сообщение провайдера об отказе содержит полный адрес запроса. Журнал
            # повторов называет код ответа и ошибку связи, а не запрос.
            response = await with_retries(
                lambda: self._client.get(
                    f"{BASE_URL}{path}",
                    params=params,
                    headers={"Authorization": f"Bearer {self._api_key}"},
                    timeout=cfg.HUNTER_TIMEOUT_SEC,
                ),
                attempts=ATTEMPTS,
                topic="платный сервис адресов",
                retry_when=transient,
            )
        except httpx.HTTPError as exc:
            # Без цепочки у несобранного запроса: в тексте исключения ключ. Платный поиск после
            # возможной доставки — свой тип: ступень считает его оплаченным (`ProviderLostError`).
            kind = ProviderLostError if paid and maybe_delivered(exc) else ProviderError
            error = kind(f"{link_words(exc)}: {reason_of(exc)}")
            raise error from None if unsent(exc) else exc

        if response.status_code == httpx.codes.UNAUTHORIZED:
            # Ключ не принят: код однозначен при любом маркере и теле, и повтор не поможет
            # ни сейчас, ни завтра — как закрытая учётка (так же у проверки адресов продаж,
            # `sales/verifier._unauthorized`).
            raise ProviderKeyRefusedError(
                "ключ платного сервиса не принят (HTTP 401) — проверить CONTACTS_HUNTER_API_KEY"
            )
        try:
            body = response.json()
        except ValueError as exc:
            raise ProviderError(
                f"ответ не разобран как JSON (HTTP {response.status_code}): {response.text[:120]!r}"
            ) from exc

        if not isinstance(body, dict):
            raise ProviderError(f"ждали объект, пришло {type(body).__name__}")

        if body.get("errors"):
            _raise_refusal(body, response.status_code)

        data = body.get("data")
        if not isinstance(data, dict):
            raise ProviderError(f"в ответе нет объекта data: {str(body)[:120]!r}")
        return data

    async def quota(self) -> Quota:
        data = await self._call("/account", {})
        searches = (data.get("requests") or {}).get("searches")
        if not isinstance(searches, dict):
            raise ProviderError("в ответе нет блока с остатком поисков — формат поменялся")
        used, available = searches.get("used"), searches.get("available")
        if not isinstance(used, int) or not isinstance(available, int):
            raise ProviderError(f"остаток пришёл не числами: {searches!r}")
        return Quota(used=used, available=available)

    async def account(self) -> HunterAccount:
        """Учётка целиком: тариф, сброс и счётчики. Бесплатный вызов (`parse_account`)."""
        return parse_account(await self._call("/account", {}))

    async def find_emails(self, host: str) -> list[Candidate]:
        data = await self._call("/domain-search", {"domain": host, "limit": 10}, paid=True)

        rows = data.get("emails")
        if not isinstance(rows, list):
            raise ProviderError(f"в ответе нет списка адресов: {str(data)[:120]!r}")

        out: list[Candidate] = []
        skipped = 0
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("value"), str):
                skipped += 1
                continue
            confidence = row.get("confidence")
            confidence = confidence if isinstance(confidence, int) else 0
            if confidence < cfg.HUNTER_MIN_CONFIDENCE:
                skipped += 1
                continue
            out.append(
                Candidate(
                    email=row["value"].strip().lower(),
                    source=ContactSource.PROVIDER,
                    confidence=confidence,
                    verified=_verification(row.get("verification")),
                )
            )

        if skipped:
            # Пропущенная строка считается: иначе смена формата выглядит
            # как «провайдер перестал находить адреса».
            logger.info(
                "платный сервис по %s: принято %d, пропущено %d (низкая уверенность или формат)",
                host,
                len(out),
                skipped,
            )
        return out
