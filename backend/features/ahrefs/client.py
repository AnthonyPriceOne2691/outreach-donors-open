"""Транспорт к Ahrefs: один запрос, его повторы и учёт расхода.

Четыре вещи, которые этот модуль обязан делать, и каждая из них про деньги
или про доступность ключа.

**Расход считается на каждом ответе.** Даже на неудачном: запрос, упавший
после списания, всё равно списал. Учёт идёт через `on_usage`, а не пишется
тут в базу — транспорт не должен знать про хранилище.

**Частота держится ниже лимита провайдера.** У Ahrefs динамический троттлинг
около 60 запросов в минуту; при превышении он отвечает 429, и дальше уже не
важно, сколько у нас осталось юнитов.

**`limit` в запросе по странам подставляется всегда.** Не параметром, который
можно забыть, а внутри метода: без него запрос возвращает все страны и
стоит в разы дороже (okf/unit-economy.md).

**Запрос, который мог дойти, не повторяется.** Замер 30.10.2026 по счётчику самого
Ahrefs: запрос, ответ на который потерян, списан целиком, а повтор пачки метрик
оплачивается заново (okf/unit-economy.md). Сеть повторяется здесь, только если
соединения не было; потерянное повторяет задача, одним слоем: прогон продолжает
разбор мёртвых (`runs/lifecycle.py`), а запрос стран падает один, на своём доноре.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

import httpx

from backend.config import ahrefs as cfg
from backend.features.ahrefs import refdomains as links
from backend.features.ahrefs import units as price
from backend.features.ahrefs.units import MAX_BATCH_TARGETS, UnitsCost
from backend.shared.net.retry import NO_CONNECTION, reason_of, unsent

logger = logging.getLogger(__name__)

# Повторяем на этих статусах: провайдер занят или сломался на своей стороне.
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
# Прочие коды не повторяются — `_raise_for_status`: 3xx и 4xx постоянные
# (ключ, права, сам запрос, сменился адрес API), 5xx нет.

MAX_ATTEMPTS = 4
BACKOFF_BASE_SEC = 2.0
# Потолок ожидания: `Retry-After` иногда приходит в минутах, и слепо ему
# доверившись, можно повесить прогон на полчаса.
MAX_BACKOFF_SEC = 60.0


class AhrefsError(RuntimeError):
    """Запрос не удался. `permanent` — повтор не поможет: ключ, права,
    неверный запрос, переадресация (сменился адрес API), непонятная форма
    ответа. Без признака — повторы запроса кончились на временном сбое,
    ответ потерян после отправки (`_lost`),
    провайдер ответил 5xx вне списка повторов (остаток квоты без повторов —
    ещё и 429 или 5xx из списка) или вместо данных пришла страница (ответ
    не JSON), и прогон стоит продолжить позже.

    `status` — код последнего ответа Ahrefs: по нему вызывающий называет отказ словами
    (ключ, права, запрос). `None` — кода не было: сеть, не собран запрос, не разобран ответ."""

    def __init__(self, message: str, *, permanent: bool = False, status: int | None = None) -> None:
        super().__init__(message)
        self.permanent = permanent
        self.status = status


@dataclass(slots=True)
class Response:
    """Ответ и то, во что он обошёлся."""

    rows: list[dict[str, Any]]
    cost: UnitsCost


@dataclass(slots=True)
class _RateLimiter:
    """Простой ограничитель: не больше N запросов в минуту.

    Скользящего окна тут достаточно — очередь у нас одна, и точность до
    десятых долей секунды не нужна. Важно лишь не влететь в 429.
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
                await asyncio.sleep(60.0 - (now - self._times[0]) + 0.01)


def _retry_delay(attempt: int, response: httpx.Response | None) -> float:
    """Сколько ждать перед повтором.

    `Retry-After` провайдера уважаем, но не безоговорочно: значение
    подрезается потолком, иначе один ответ способен остановить прогон надолго.
    """
    if response is not None:
        raw = response.headers.get("retry-after")
        if raw:
            try:
                return min(float(raw), MAX_BACKOFF_SEC)
            except ValueError:
                # Провайдер прислал Retry-After в формате, который мы не читаем
                # (например, дату вместо секунд). Откатываемся на экспоненту,
                # но молчать об этом нельзя: если формат сменился насовсем,
                # мы будем ждать не столько, сколько просят.
                logger.debug("Retry-After не разобран: %r — беру экспоненту", raw)
    return min(BACKOFF_BASE_SEC**attempt, MAX_BACKOFF_SEC)


class AhrefsClient:
    """Клиент Ahrefs. Ходит только туда, куда нужно нам, и считает расход."""

    def __init__(
        self,
        *,
        api_key: str = cfg.API_KEY,
        base_url: str = cfg.BASE_URL,
        timeout_s: float = cfg.TIMEOUT_S,
        rate_limit_per_min: int = cfg.RATE_LIMIT_PER_MIN,
        on_usage: Callable[[str, UnitsCost], None] | None = None,
        http: httpx.AsyncClient | None = None,
    ) -> None:
        self.on_usage = on_usage
        """Куда сообщать о расходе. Открыто намеренно: прогон подключает свою
        копилку к уже созданному клиенту, а транспорт про базу не знает."""
        self._limiter = _RateLimiter(per_minute=rate_limit_per_min)
        self._http = http or httpx.AsyncClient(
            base_url=base_url,
            timeout=timeout_s,
            headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"},
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def batch_metrics(self, hosts: Sequence[str], select: Sequence[str]) -> Response:
        """Метрики пачкой. Больше `MAX_BATCH_TARGETS` за раз провайдер не берёт.

        Мелкие пачки невыгодны из-за минимума на запрос: маленькая пачка на
        просеве стоит столько же, сколько пачка в разы больше.
        """
        if not hosts:
            return Response(rows=[], cost=UnitsCost(None, None, None))
        if len(hosts) > MAX_BATCH_TARGETS:
            raise ValueError(
                f"В один пакет помещается {MAX_BATCH_TARGETS} доменов, передано {len(hosts)}"
            )
        payload = {
            "select": list(select),
            "targets": [{"url": h, "mode": "subdomains", "protocol": "both"} for h in hosts],
        }
        return await self._request(
            "POST",
            "/v3/batch-analysis/batch-analysis",
            operation="batch_metrics",
            worst=price.batch_cost(len(hosts), price.batch_units(select)),
            json=payload,
        )

    async def metrics_by_country(self, host: str, date: str, *, top_n: int = 5) -> Response:
        """Органический трафик по странам — только топ-N.

        `limit` и `order_by` подставляются здесь и всегда. Сделать их
        параметром вызова значило бы однажды его не передать и заплатить
        в разы больше, ничего не заметив.
        """
        if top_n <= 0:
            raise ValueError("top_n должен быть положительным: без лимита запрос стоит 1650 юнитов")
        params = {
            "target": host,
            "date": date,
            "mode": "subdomains",
            "protocol": "both",
            "volume_mode": "monthly",
            "select": "country,org_traffic",
            "order_by": "org_traffic:desc",
            "limit": top_n,
        }
        return await self._request(
            "GET",
            "/v3/site-explorer/metrics-by-country",
            operation="by_country",
            worst=price.by_country_cost(top_n),
            params=params,
        )

    async def limits_and_usage(self) -> dict[str, Any]:
        """Остаток квоты. Запрос бесплатный — проверено замером.

        Это единственный источник правды об остатке. Своя таблица расхода
        знает только про наши траты, а ключ общий с соседней
        системой: сосед в нашу таблицу не пишет и не должен.
        """
        what = "Остаток квоты недоступен"
        try:
            response = await self._http.get("/v3/subscription-info/limits-and-usage")
        except httpx.HTTPError as exc:
            # Наружу идёт один тип ошибки: вызывающему важно не «что сломалось»,
            # а «остаток неизвестен, тратить нельзя». Несобранный запрос — без
            # цепочки причин: в тексте исключения заголовок с ключом.
            error = AhrefsError(f"{what}: {reason_of(exc)}", permanent=unsent(exc))
            raise error from None if unsent(exc) else exc
        # Отказ по коду — теми же словами и с тем же признаком, что у платных
        # запросов. До 08.10.2026 здесь был `raise_for_status()` внутри `except`
        # выше: текст — repr исключения httpx без тела ответа, а `permanent`
        # не ставился никогда, и для отозванного ключа тоже.
        _raise_for_status(response, what)
        payload = _json(response, what)
        data = payload.get("limits_and_usage") if isinstance(payload, dict) else None
        if not isinstance(data, dict):
            raise AhrefsError("Ahrefs не вернул остаток квоты")
        return data

    async def serp_overview(self, keyword: str, country: str, date: str) -> Response:
        """Выдача по ключевому слову.

        `select` намеренно минимальный: с метриками домена тот же запрос
        в разы дороже, а DR и трафик дешевле взять пакетом. Эндпоинт
        запасной — основной источник выдачи намного дешевле, см.
        okf/unit-economy.md.
        """
        params = {
            "keyword": keyword,
            "country": country.lower(),
            "date": date,
            "select": "position,url",
        }
        return await self._request(
            "GET",
            "/v3/serp-overview/serp-overview",
            operation="serp",
            worst=price.UNITS_SERP_OVERVIEW,
            params=params,
        )

    async def refdomains(
        self,
        target: str,
        *,
        where: links.RefdomainsFilter,
        limit: int,
        mode: str = "subdomains",
    ) -> Response:
        """Ссылающиеся домены цели — до `limit` строк, сильнейшие первыми (`ahrefs/refdomains`).

        Пороги — в `where`, на стороне Ahrefs: строки вне них не приходят и не оплачиваются.
        `history=live` — только те, кто ссылается сейчас: потерянная ссылка о площадке уже
        ничего не говорит. `limit` подставляется всегда и не больше `MAX_ROWS`: без него
        ответ — весь список цели, и платим за каждую строку.
        """
        if mode not in links.MODES:
            raise ValueError(
                f"Режим цели «{mode}» Ahrefs не знает: {', '.join(sorted(links.MODES))}"
            )
        if not 1 <= limit <= links.MAX_ROWS:
            raise ValueError(
                f"Строк в списке — от 1 до {links.MAX_ROWS} за запрос, передано {limit}: "
                "больше Ahrefs не отдаёт, а без предела платим за весь список"
            )
        params = {
            "target": target,
            "mode": mode,
            "protocol": "both",
            "history": "live",
            "select": ",".join(links.SELECT),
            "where": where.where(),
            "order_by": links.ORDER_BY,
            "limit": limit,
        }
        return await self._request(
            "GET",
            links.PATH,
            operation=links.OPERATION,
            worst=links.list_units(limit, links.row_units(links.SELECT, where.fields)),
            rows_key=links.ROWS_KEY,
            params=params,
        )

    async def _request(
        self,
        method: str,
        path: str,
        *,
        operation: str,
        worst: int,
        rows_key: str | None = None,
        **kwargs: Any,
    ) -> Response:
        """Запрос с повторами и расходом. `worst` — цена запроса по смете: её пишет журнал,
        когда ответ потерян (`UnitsCost.lost_call`). `rows_key` — под каким ключом ответ кладёт
        строки, когда метод его называет (`_rows`)."""
        last_error: Exception | None = None
        #: Что сказала последняя неудачная попытка — без имени операции: оно
        #: стоит в начале итоговой строки один раз.
        last_reason = ""
        #: Код последнего ответа из повторяемых — уходит в отказ, когда повторы кончились.
        last_status: int | None = None

        for attempt in range(1, MAX_ATTEMPTS + 1):
            await self._limiter.acquire()
            try:
                response = await self._http.request(method, path, **kwargs)
            except NO_CONNECTION as exc:
                last_error, last_reason = exc, reason_of(exc)
                logger.debug(
                    "Ahrefs %s: сетевая ошибка на попытке %s из %s — %s",
                    operation,
                    attempt,
                    MAX_ATTEMPTS,
                    last_reason,
                )
                if attempt == MAX_ATTEMPTS:
                    break
                await asyncio.sleep(_retry_delay(attempt, None))
                continue
            except httpx.HTTPError as exc:
                if unsent(exc):
                    # Не собран у нас — повтор соберёт так же, а текст
                    # исключения несёт заголовок с ключом.
                    raise AhrefsError(f"{operation}: {reason_of(exc)}", permanent=True) from None
                raise self._lost(operation, exc, worst) from exc

            # Расход считаем до разбора тела: неудачный запрос тоже списывает.
            cost = UnitsCost.from_headers(response.headers)
            if cost.actual is None and cost.estimated is None:
                # Расход неизвестен. Молча записать ноль значит занизить учёт
                # и однажды удивиться счёту: ключ общий с соседней системой.
                logger.warning("Ahrefs %s не вернул заголовки расхода — трата не учтена", operation)
            if self.on_usage is not None and cost.known:
                # Записываем и бесплатные запросы: часть ответов Ahrefs отдаёт
                # из кэша за ноль, и журнал без этих строк выглядит так, будто
                # запросов не делали.
                self.on_usage(operation, cost)

            if response.status_code in RETRY_STATUSES:
                # Текст провайдера кладётся в ошибку СРАЗУ. Без него исход
                # «не удалось, попыток: N» одинаков для перегрузки и для
                # исчерпанных юнитов, а это разные вещи: первое пройдёт
                # само, второе не пройдёт никогда. 429 здесь по-прежнему
                # повторяется — гадать по коду мы не беремся, — но
                # человек увидит, что именно сказал Ahrefs.
                last_reason = f"{response.status_code} {response.text[:200]}"
                last_status = response.status_code
                last_error = AhrefsError(f"{operation}: {last_reason}", status=last_status)
                if attempt == MAX_ATTEMPTS:
                    break
                delay = _retry_delay(attempt, response)
                logger.warning(
                    "Ahrefs %s ответил %s, повтор через %.1f с (попытка %s из %s)",
                    operation,
                    response.status_code,
                    delay,
                    attempt,
                    MAX_ATTEMPTS,
                )
                await asyncio.sleep(delay)
                continue

            _raise_for_status(response, operation)
            rows = _rows(_json(response, operation), operation, rows_key)
            return Response(rows=rows, cost=cost)

        # Имя операции — один раз: до 09.10.2026 хвост брался из `last_error`,
        # который сам начинается с него («batch_metrics: не удалось за 4 попыток —
        # batch_metrics: 503»), а у сетевой ошибки httpx бывал пустым.
        raise AhrefsError(
            f"{operation}: не удалось, попыток: {MAX_ATTEMPTS} — {last_reason}", status=last_status
        ) from last_error

    def _lost(self, operation: str, exc: httpx.HTTPError, worst: int) -> AhrefsError:
        """Запрос мог дойти, а ответа нет: `AhrefsError` без повтора.

        Заголовков цены нет: расход получает цену по смете строкой-оценкой (`UnitsCost.lost_call`,
        до 30.11.2026 не писал ничего), а точный остаток по-прежнему считает сам Ahrefs
        (`limits_and_usage`).
        """
        if self.on_usage is not None:
            self.on_usage(operation, UnitsCost.lost_call(worst))
        reason = reason_of(exc)
        logger.warning(
            "Ahrefs %s: ответ потерян (%s) — запрос мог быть оплачен, в расход — оценка %s юн.",
            operation,
            reason,
            worst,
        )
        return AhrefsError(
            f"{operation}: ответ Ahrefs потерян, запрос мог быть оплачен, поэтому не повторён — "
            f"{reason}"
        )


def _raise_for_status(response: httpx.Response, operation: str) -> None:
    """Код ответа не 2xx — `AhrefsError` словами, а не исключение httpx.

    До 08.10.2026 здесь стоял `raise_for_status()` httpx, и его голый
    `HTTPStatusError` проходил мимо всех `except AhrefsError`: 402, 410 или
    переадресация роняли сбор стран целиком вместо «страны не получены»
    и пересчёт кандидатов вместо «DR не проверен». А отказ по ключу, правам
    или запросу (400, 401, 403, 404, 422) шёл своей веткой сырым ответом —
    «batch_metrics: 403 forbidden», — и экран прогонов показывал вместо него
    «техническая ошибка (AhrefsError)»: причину он берёт как есть, только
    если она написана по-русски (`runs/reasons.py`).

    Постоянны 3xx и 4xx: переадресацию никто не настраивал — клиент за ней
    не ходит, значит, сменился адрес API, — а отказ по ключу, правам или
    запросу повтор не исправит. Не постоянны 5xx — сбой на стороне
    провайдера, прогон стоит продолжить позже, — и 429: частоту лечит время.
    Коды повторов сюда приносит только остаток квоты: платный запрос
    повторяет их сам. Текст собран из ответа — код, куда переадресация,
    начало тела (пустое — словами кода); заголовков запроса, а с ними ключа,
    в нём нет.
    """
    if response.is_success:
        return
    status = response.status_code
    moved = (
        f" — переадресация на {response.headers['location']}"
        if response.has_redirect_location
        else ""
    )
    said = response.text[:200].strip() or response.reason_phrase
    raise AhrefsError(
        f"{operation}: Ahrefs ответил {status}{moved}: {said}",
        permanent=status < 500 and status not in RETRY_STATUSES,
        status=status,
    )


def _json(response: httpx.Response, what: str) -> Any:
    """Тело ответа как JSON; не JSON — `AhrefsError` словами, а не `ValueError`.

    Ответ 200 со страницей вместо данных — посредник, заглушка на время работ —
    не поломка нашего кода и не смена формы ответа (та постоянная, `_rows`):
    повтор может помочь, поэтому ошибка не постоянная. Без обёртки
    `JSONDecodeError` проходил мимо всех `except AhrefsError`: проход сторожа
    тишины падал целиком, вместе с тревогами доноров, а запуск прогона вместо
    «не удалось узнать остаток» падал технической ошибкой разбора.
    """
    try:
        return response.json()
    except ValueError as exc:
        raise AhrefsError(
            f"{what}: ответ Ahrefs не разобран как JSON — {response.text[:200]!r}"
        ) from exc


def _rows(payload: Any, operation: str, key: str | None = None) -> list[dict[str, Any]]:
    """Ahrefs кладёт список под разными ключами в зависимости от эндпоинта
    (`metrics`, `domains`, …). Берём первый список — имя ключа нам не нужно.
    Назван `key` (списки конкурентов, `refdomains`) — только он: первое списочное
    значение ответа могло бы оказаться не тем списком, а его нет — смена формы ответа.

    Форму, которую не удалось разобрать, считаем поломкой, а не пустым
    ответом. Разница принципиальная: пустой ответ значит «провайдер ничего
    не знает про эти домены», а неразобранная форма — «провайдер сменил
    ответ, и мы больше его не понимаем». Вернув на второе пустой список, мы
    получили бы прогон, где все домены «неизвестны», и искали бы причину
    в данных, а не в коде.
    """
    if key is not None:
        named = payload.get(key) if isinstance(payload, dict) else None
        if isinstance(named, list):
            return [r for r in named if isinstance(r, dict)]
        raise AhrefsError(
            f"{operation}: в ответе Ahrefs нет списка «{key}» — скорее всего, провайдер "
            "изменил форму ответа.",
            permanent=True,
        )
    if isinstance(payload, list):
        return [r for r in payload if isinstance(r, dict)]
    if isinstance(payload, dict):
        for value in payload.values():
            if isinstance(value, list):
                return [r for r in value if isinstance(r, dict)]
            if isinstance(value, dict):
                return [value]
    raise AhrefsError(
        f"{operation}: ответ Ahrefs не разобран — ожидался список строк, "
        f"получено {type(payload).__name__}. Скорее всего, провайдер изменил "
        f"форму ответа.",
        permanent=True,
    )
