"""Что пойдёт в прогон и во что это станет — до первой траты.

Отдельно от исполнения намеренно. Здесь живут два отсева и смета,
и именно здесь ошибка стоит денег: домен, пропущенный сюда зря,
оплачивается по всем трём ступеням, а отсечённый зря — теряется молча.

    выдача → нормализация → дедупликация
           → гейт исключений (бесплатен)
           → отсев уже проверенных (бесплатен)
           → смета и проверка капа

**Кап проверяется до первого платного запроса.** Узнать о превышении
на середине прогона — значит уже потратить половину.

**Оба отсева идут до сметы.** Показывать в цене прогона домены, за
которые платить не придётся, было бы обманом — и кэш перестал бы
быть виден человеку.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol
from weakref import WeakValueDictionary

from backend.config import filters as filters_cfg
from backend.features.ahrefs.units import COUNTRY_CALL_SHARE, RunEstimate, estimate_run
from backend.features.core.domain import Stage
from backend.features.donors.host import normalize_host
from backend.features.runs.budget import CapExceededError
from backend.features.runs.exclusions import ExclusionReason, counts
from backend.features.serp.protocol import (
    SerpProvider,
    SerpResult,
    SerpRows,
    SerpWatch,
    distinct_keywords,
    keyword_key,
    refusal_scope,
)


class FreshnessSource(Protocol):
    """Кто знает, по каким доменам данные ещё годны."""

    async def fresh_hosts(self, hosts: Sequence[str], *, ttl_days: int) -> set[str]:
        """Домены с непросроченными метриками — за них уже заплачено.

        Срок — версии настроек прогона (`RunRequest.metrics_ttl_days`).
        """
        ...


class ExclusionSource(Protocol):
    """Кто знает, каких доменов нам не надо вовсе.

    Отдельный протокол, а не метод предыдущего: свежесть спрашивают
    у доноров, исключения — у стоп-листа, поставщиков и писем. Сведя
    их в один источник, мы получили бы репозиторий, знающий про всё.
    """

    async def excluded_hosts(
        self, hosts: Sequence[str], *, stage: Stage = ..., now: datetime | None = ...
    ) -> dict[str, ExclusionReason]:
        """Домены, которые в прогон не идут, и почему по каждому."""
        ...


@dataclass(frozen=True, slots=True)
class SerpText:
    """Что выдача написала о домене: заголовок, описание и адрес страницы."""

    url: str
    title: str | None = None
    description: str | None = None

    @property
    def empty(self) -> bool:
        return not (self.title or self.description)

    def as_dict(self) -> dict[str, Any]:
        return {"url": self.url, "title": self.title, "description": self.description}

    @classmethod
    def restored(cls, payload: dict[str, Any]) -> SerpText:
        return cls(
            url=str(payload.get("url", "")),
            title=payload.get("title"),
            description=payload.get("description"),
        )


def saved_texts(candidates: dict[str, Any] | None) -> dict[str, SerpText]:
    """Страницы выдачи, сохранённые в строке прогона (`runs.candidates`).

    У прогонов, собранных до сохранения текста, их нет — пустой словарь.
    Запись без адреса пропускается: страница без адреса не страница.
    """
    texts = (candidates or {}).get("texts")
    if not isinstance(texts, dict):
        return {}
    return {
        host: SerpText.restored(value)
        for host, value in texts.items()
        if isinstance(value, dict) and value.get("url")
    }


#: Чем сократить прогон, когда точная смета не помещается, — по источнику кандидатов
#: (`Candidates.trim`): у выдачи — ключи и глубину выдачи, у списков конкурентов
#: (`runs/competitors.SOURCE_KIND`) — конкурентов и глубину списка.
TRIM = "Или сократите список ключей или глубину выдачи"
SOURCE_TRIMS = {"competitors": "Или уберите конкурента, или уменьшите глубину списка"}


@dataclass(frozen=True, slots=True)
class Candidates:
    """Что дала выдача после нормализации и дедупликации."""

    hosts: list[str]
    keywords: int
    results: int
    empty_keywords: list[str]
    dropped: int
    """Строк выдачи, из которых не удалось получить домен."""

    cost_usd: float = 0.0
    """Во что обошлась эта выдача. Ноль у восстановленной: за неё уже
    заплачено и уже записано в журнал прошлой попыткой, а вторая строка
    расхода превратила бы продолжение прогона в удвоение счёта."""

    texts: dict[str, SerpText] = field(default_factory=dict)
    """Заголовок, описание и адрес ВЕРХНЕЙ позиции каждого домена.

    ⚠ Это не украшение выдачи, а единственный текст, по которому судья
    площадки отличает сайт, продающий своё, от того, кто пишет про чужое.
    Он уже оплачен вместе с выдачей и приходит даже от тех, кто не пустит
    нас на сайт, — а таких немало, и закрываются в основном крупные
    бренды, то есть ровно те, кого важнее всего опознать.

    Берётся ВЕРХНЯЯ позиция домена: она пришла под наш ключ, значит это
    страница по теме, а не витрина магазина. Замер 23.09: заглавная
    страница и статья одного и того же сайта дают разные вердикты, и
    ошибается именно заглавная."""

    lost_keywords: list[str] = field(default_factory=list)
    """Ключи, выдачу по которым провайдер не отдал: заплачено, а не пришло.

    Не то же, что `empty_keywords` («по ключу ничего не нашлось»): до
    25.09.2026 недождавшийся ключ попадал туда же, и прогон, у которого
    провайдер не успел отдать часть выдачи, выглядел прогоном по неудачным
    ключам. Экран истории показывает их отдельной меткой."""

    found_by: dict[str, list[str]] = field(default_factory=dict)
    """По каким ключам нашёлся каждый домен, в порядке выдачи.

    Без этой связи нельзя сказать, какие ключи дают доноров, а какие —
    вендоров и каталоги: прогон 23.09.2026 показал, что
    «best X software» приносит в основном сами продукты, а «write for us» —
    площадки, но посчитать это удалось только по адресам страниц. Связь
    уже оплачена вместе с выдачей и весит мало."""

    source: dict[str, Any] = field(default_factory=dict)
    """Откуда кандидаты, если не из выдачи: журнал ссылок конкурентов (`runs/competitors.py`) —
    что спросили, что пришло, во что обошлось и что выброшено почему. Пусто — выдача."""

    refused_keywords: list[str] = field(default_factory=list)
    """Ключи, по которым источник явно отказал."""

    unparsed_results: int = 0
    """Ошибки разбора ответа или отдельных позиций до нормализации адресов."""

    @property
    def serp_summary(self) -> dict[str, int]:
        """Пустые выдачи и отказы считаются по ключам, ошибки — по элементам."""
        return {
            "empty": len(self.empty_keywords),
            "refused": len(self.refused_keywords),
            "unparsed": self.unparsed_results,
        }

    @property
    def trim(self) -> str:
        """Чем сократить прогон в отказе сметы — по источнику кандидатов (`SOURCE_TRIMS`)."""
        return SOURCE_TRIMS.get(str(self.source.get("kind") or ""), TRIM)

    @property
    def duplicates(self) -> int:
        """Сколько адресов схлопнулось в уже известные домены. Это и есть
        экономия дедупликации: каждый схлопнутый — непотраченные юниты."""
        return self.results - self.dropped - len(self.hosts)

    def as_dict(self) -> dict[str, Any]:
        """Для хранения в строке прогона. Поля перечислены руками: молча
        уехавшее поле — это молча потерянная выдача, за которую платили."""
        return {
            "hosts": list(self.hosts),
            "keywords": self.keywords,
            "results": self.results,
            "empty_keywords": list(self.empty_keywords),
            "refused_keywords": list(self.refused_keywords),
            "unparsed_results": self.unparsed_results,
            "lost_keywords": list(self.lost_keywords),
            "dropped": self.dropped,
            # Цена сохраняется ради отчёта, а не ради повторной записи:
            # `restored()` намеренно возвращает ноль.
            "cost_usd": self.cost_usd,
            # Текст едет вместе с выдачей: продолжение прогона не покупает
            # её заново, а без текста судья на второй попытке ослеп бы.
            "texts": {host: text.as_dict() for host, text in self.texts.items()},
            "found_by": {host: list(keys) for host, keys in self.found_by.items()},
            "source": dict(self.source),
        }

    @classmethod
    def restored(cls, payload: dict[str, Any]) -> Candidates:
        """Выдача, сохранённая прошлой попыткой того же прогона.

        **Цена сознательно не восстанавливается.** Продолжение прогона
        ничего у провайдера не покупает, и строка расхода на ту же
        выдачу второй раз означала бы счёт вдвое больше настоящего.
        """
        return cls(
            hosts=list(payload["hosts"]),
            keywords=int(payload["keywords"]),
            results=int(payload["results"]),
            empty_keywords=list(payload.get("empty_keywords", ())),
            refused_keywords=list(payload.get("refused_keywords", ())),
            unparsed_results=int(payload.get("unparsed_results", 0)),
            lost_keywords=list(payload.get("lost_keywords", ())),
            dropped=int(payload.get("dropped", 0)),
            texts={
                host: SerpText.restored(value)
                for host, value in (payload.get("texts") or {}).items()
            },
            found_by={host: list(keys) for host, keys in (payload.get("found_by") or {}).items()},
            source=dict(payload.get("source") or {}),
        )


@dataclass(frozen=True, slots=True)
class RunPlan:
    """Смета прогона до его запуска."""

    candidates: Candidates
    fresh: list[str]
    new: list[str]
    estimate: RunEstimate
    #: Доля запросов по странам, с которой считалась смета: экономия
    #: считается по ней же, иначе «сэкономлено» и «смета» разошлись бы.
    country_share: float = COUNTRY_CALL_SHARE
    #: Домены, отсечённые гейтом, и причина по каждому. Они не входят
    #: ни в смету, ни в `fresh`: за них не платили и платить не будут.
    excluded: dict[str, ExclusionReason] = field(default_factory=dict)

    @property
    def considered(self) -> int:
        """Сколько доменов дошло до вопроса о цене — после гейта."""
        return len(self.fresh) + len(self.new)

    @property
    def savings_from_cache(self) -> int:
        """Во что обошёлся бы прогон, если бы срока годности не было."""
        return self._cost(self.considered) - self.estimate.total

    @property
    def savings_from_gate(self) -> int:
        """Во что обошлись бы домены, отсечённые гейтом.

        Считается отдельно от кэша намеренно. Сложив их, мы получили бы
        одно число «сэкономлено» и потеряли бы единственный способ
        увидеть, что стоп-лист работает: он экономит ровно столько.
        """
        return self._cost(len(self.candidates.hosts)) - self._cost(self.considered)

    def _cost(self, domains: int) -> int:
        return estimate_run(domains, country_share=self.country_share).total

    @property
    def excluded_by_reason(self) -> dict[str, int]:
        return counts(self.excluded)


@dataclass(slots=True)
class _SearchResults:
    """Позиции и счётчики одной покупки в порядке ответа источника."""

    best_positions: dict[str, int] = field(default_factory=dict)
    texts: dict[str, SerpText] = field(default_factory=dict)
    found_by: dict[str, list[str]] = field(default_factory=dict)
    results: int = 0
    dropped: int = 0
    empty: list[str] = field(default_factory=list)
    unparsed: int = 0

    def add_keyword(self, keyword: str, rows: list[SerpResult], refused: set[str]) -> None:
        errors = rows.unparsed if isinstance(rows, SerpRows) else 0
        self.unparsed += errors
        if not rows and not errors and keyword_key(keyword) not in refused:
            self.empty.append(keyword)
        for row in rows:
            self._add_row(keyword, row)

    def _add_row(self, keyword: str, row: SerpResult) -> None:
        self.results += 1
        host = normalize_host(row.url)
        if not host:
            self.dropped += 1
            return
        keys = self.found_by.setdefault(host, [])
        if keyword not in keys:
            keys.append(keyword)
        # Лучшая позиция может прийти позже. При равенстве оставляем первую страницу.
        if host not in self.best_positions or row.position < self.best_positions[host]:
            self.best_positions[host] = row.position
            self.texts[host] = SerpText(url=row.url, title=row.title, description=row.description)


# Накопительный счётчик принадлежит экземпляру источника. Блокировка живёт,
# пока есть покупатель или ожидающие его прогоны, и не удерживает сам источник.
_purchase_locks: WeakValueDictionary[int, asyncio.Lock] = WeakValueDictionary()


async def gather_candidates(
    provider: SerpProvider,
    keywords: Sequence[str],
    country: str,
    *,
    depth_pages: int = 1,
    start_page: int = 1,
    watch: SerpWatch | None = None,
    watch_factory: Callable[[float], SerpWatch] | None = None,
) -> Candidates:
    """Выдача по ключам → уникальные корневые домены.

    Порядок сохраняется: первым идёт домен, встреченный выше в выдаче.
    На отладке это удобнее случайного порядка множества. `watch` — ход покупки
    и номера задач (`serp.protocol.SerpWatch`), `start_page` — первая покупаемая
    страница (`serp.protocol.SerpPages`).
    """
    # Оба замера и покупка должны относиться к одному прогону. Другие экземпляры
    # источника и параллельные запросы внутри самой покупки остаются независимыми.
    lock = _purchase_locks.setdefault(id(provider), asyncio.Lock())
    async with lock:
        before = getattr(provider, "spent", 0.0)
        # Слушатель постановки получает исходный счётчик именно этой покупки.
        if watch_factory is not None:
            watch = watch_factory(before)
        with refusal_scope() as refused:
            answer = await provider.search(
                keywords, country, depth_pages=depth_pages, **_named(watch, start_page)
            )
        cost = max(0.0, getattr(provider, "spent", 0.0) - before)
    refused_keys = [key for key in distinct_keywords(keywords) if keyword_key(key) in refused]
    # При отказе на постановке источник может не добавить ключ в словарь выдачи.
    answered = {keyword_key(key) for key in answer}
    missing_refusals = [key for key in refused_keys if keyword_key(key) not in answered]

    collected = _SearchResults()
    for keyword, rows in answer.items():
        collected.add_keyword(keyword, rows, refused)

    return Candidates(
        hosts=list(collected.best_positions),
        keywords=len(answer) + len(missing_refusals),
        results=collected.results,
        empty_keywords=collected.empty,
        refused_keywords=refused_keys,
        unparsed_results=collected.unparsed,
        lost_keywords=[key for key in _lost(keywords, answer) if keyword_key(key) not in refused],
        dropped=collected.dropped,
        cost_usd=cost,
        texts=collected.texts,
        found_by=collected.found_by,
    )


def _named(watch: SerpWatch | None, start_page: int) -> dict[str, Any]:
    """Доводы источника, которые уходят, только когда названы не умолчанием.

    Заглушки выдачи в тестах знают прежнюю подпись — без `watch` и `start_page`, —
    и прежний вызов остаётся прежним: доноры смещения не просят."""
    named: dict[str, Any] = {}
    if watch is not None:
        named["watch"] = watch
    if start_page != 1:
        named["start_page"] = start_page
    return named


def _lost(keywords: Sequence[str], answer: dict[str, Any]) -> list[str]:
    """Запрошенные ключи, которых нет в ответе источника.

    Источник сводит повторы правилом выдачи (`serp.protocol.keyword_key`):
    « ключ» и «Ключ» в ответе — тот же «ключ». Сверка — тем же правилом, иначе
    полная выдача числилась бы потерянной. Потерянный назван, как его прислали.
    """
    answered = {keyword_key(key) for key in answer}
    requested: dict[str, str] = {}
    for key in keywords:
        requested.setdefault(keyword_key(key), key)
    return [key for same, key in requested.items() if same and same not in answered]


async def plan_run(
    candidates: Candidates,
    freshness: FreshnessSource,
    *,
    units_left: int,
    limit: Callable[[int], str] | None = None,
    exclusions: ExclusionSource | None = None,
    stage: Stage = Stage.DONORS,
    country_share: float = COUNTRY_CALL_SHARE,
    metrics_ttl_days: int = filters_cfg.METRICS_TTL_DAYS,
) -> RunPlan:
    """Смета и проверка капа. Бросает `CapExceededError`, если не помещаемся.

    Два отсева, и оба до сметы. Сначала гейт: домен из стоп-листа,
    поставщик агентства и тот, кто промолчал на письмо, до провайдера
    не доходят вовсе. Потом свежесть: за оставшихся уже заплачено,
    и показывать их в цене прогона было бы обманом.

    Порядок именно такой, потому что гейт бесплатен, а его ответ
    окончателен: спрашивать свежесть у домена, которому мы всё равно
    не напишем, незачем.

    «Не проверен» без стран (`repository.countries_missing`) — в новых,
    и смета считает его целиком, хотя прогон доберёт ему только страны:
    смета — верхняя граница.

    Срок годности метрик — версии настроек прогона: оба боевых вызова его
    передают, умолчание конфига — уступка тестам.

    Источник исключений необязателен: без него остаётся прежнее
    поведение. Умолчание здесь — уступка вызывающим из тестов,
    а не режим работы; оба боевых вызова передают его всегда.
    """
    excluded: dict[str, ExclusionReason] = {}
    if exclusions is not None:
        excluded = await exclusions.excluded_hosts(candidates.hosts, stage=stage)

    wanted = [h for h in candidates.hosts if h not in excluded]
    fresh = await freshness.fresh_hosts(wanted, ttl_days=metrics_ttl_days)
    new = [h for h in wanted if h not in fresh]
    estimate = estimate_run(len(new), country_share=country_share)

    if estimate.total > units_left:
        # Упор — словами: «поднимите кап» при кончившемся ключе Ahrefs вёл поднимать кап
        # зря (16.10.2026). Без упора — прежний совет: так зовут план тесты и консоль.
        advice = (
            f"{limit(estimate.total)}. {candidates.trim}"
            if limit
            else "сократите список ключей или поднимите кап"
        )
        raise CapExceededError(
            f"Прогон обойдётся в {estimate.total} юнитов, доступно {units_left}. "
            f"Новых доменов {len(new)} из {len(candidates.hosts)}; {advice}."
        )

    return RunPlan(
        candidates=candidates,
        fresh=sorted(fresh),
        new=new,
        estimate=estimate,
        country_share=country_share,
        excluded=excluded,
    )
