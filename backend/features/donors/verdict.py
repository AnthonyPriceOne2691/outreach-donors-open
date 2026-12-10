"""Вердикт по донору: пороги  и сроки годности .

Порядок проверок повторяет порядок оплаты, а не читаемости. По замеру
(okf/unit-economy.md) просев по DR в разы дешевле остальных трёх порогов, а страны
дороже всего. Поэтому DR проверяется отдельной первой ступенью: он отсекает
часть доменов до того, как мы заплатим за них полную цену.

«Не проверен» — не отказ. Если Ahrefs не вернул данных, домен помечается
отдельным статусом и попадает в отчёт: это повод добрать позже,
а не закрыть сайт навсегда.

**Крупный сайт по DR — «не подходит» по ТЗ** (решение владельца 11.10.2026): список «кому
не пишем» Этапа 2 распространяется на Этап 1, и крупный сайт отсекается на той
же первой ступени, по цене просева, — полных метрик и стран ему не покупаем. С 12.10.2026
граница — порог версии настроек (`Thresholds.max_dr`; по ТЗ все пороги — числа
в настройках прогона), умолчание — в конфиге. Остальные строки списка — по
имени домена, до Ahrefs (`runs.exclusions.by_name`), и на выходах
(`runs.exclusions.not_writing`).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from backend.config import filters
from backend.features.core.domain import DonorStatus

#: Граница крупного сайта в «кому не пишем» — по строке ТЗ; та же граница у обхода
#: (`crawl.big_sites.MAX_DR`). Строго больше: DR на самой границе — ещё не крупный. Умолчание
#: конфига — для первой версии настроек; прогон судит порогом своей версии.
BIG_SITE_DR: int = filters.MAX_DR
#: Чем кончается причина отказа крупному сайту: по ней отчёт узнаёт её среди отказов.
BIG_SITE_WORDS = "крупным сайтам не пишем"


def big_site_reason(max_dr: int) -> str:
    """Причина отказа крупному сайту — словами, с порогом версии."""
    return f"DR > {max_dr} — {BIG_SITE_WORDS}"


def big_site_bound(reason: str | None) -> int | None:
    """Порог из причины отказа крупному сайту — обратно `big_site_reason`: «DR > 80 — …» → 80.

    Колонка DR — целая: крупный сайт с DR 80,4 лежит в ней числом 80, и по ней одной порог 80
    его уже не узнаёт. Причина помнит, что замер видел DR выше порога (аудит 20.10.2026).
    Не причина крупного сайта — `None`."""
    if not reason or not reason.endswith(BIG_SITE_WORDS):
        return None
    bound = reason.split(" — ", maxsplit=1)[0].removeprefix("DR >").strip()
    return int(bound) if bound.isdigit() else None


@dataclass(frozen=True, slots=True)
class Thresholds:
    """Пороги отбора. Приходят из настроек прогона, а не из кода: смена порога
    не должна переписывать вердикты прошлых прогонов."""

    min_dr: int
    min_org_traffic: int
    min_refdomains: int
    min_keywords: int
    #: DR выше — крупный сайт: «не подходит», ему не пишем (по ТЗ).
    max_dr: int = BIG_SITE_DR


@dataclass(frozen=True, slots=True)
class Metrics:
    """Метрики домена. `None` означает «Ahrefs не дал», а не «ноль»."""

    dr: float | None = None
    org_traffic: int | None = None
    refdomains: int | None = None
    org_keywords: int | None = None


@dataclass(frozen=True, slots=True)
class Verdict:
    """Решение и его объяснение — то, что увидит человек в отчёте прогона."""

    status: DonorStatus
    reason: str

    @property
    def is_rejection(self) -> bool:
        return self.status is DonorStatus.UNSUITABLE


def check_dr(dr: float | None, thresholds: Thresholds) -> Verdict | None:
    """Первая ступень: только DR.

    Возвращает вердикт, если вопрос решён, и `None`, если домен прошёл дальше
    и за него стоит платить за остальные метрики. Крупному сайту (DR выше
    `max_dr`) платить дальше незачем: ему не пишем по ТЗ.
    """
    if dr is None:
        return Verdict(DonorStatus.UNCHECKED, "Ahrefs не вернул DR")
    if dr < thresholds.min_dr:
        return Verdict(DonorStatus.UNSUITABLE, f"DR {dr:.0f} ниже {thresholds.min_dr}")
    if dr > thresholds.max_dr:
        return Verdict(DonorStatus.UNSUITABLE, big_site_reason(thresholds.max_dr))
    return None


def check_metrics(metrics: Metrics, thresholds: Thresholds) -> Verdict | None:
    """Вторая ступень: остальные три порога.

    Порядок внутри ступени — от самого отсеивающего к наименее: по замеру
    трафик убирает больше всех, число ключей — ещё часть, а реф. домены поверх
    этих двух не отсекают ничего. Дешевле назвать причину сразу верную.
    """
    if (verdict := check_dr(metrics.dr, thresholds)) is not None:
        return verdict

    checks: list[tuple[str, int | None, int]] = [
        ("органический трафик", metrics.org_traffic, thresholds.min_org_traffic),
        ("ключей", metrics.org_keywords, thresholds.min_keywords),
        ("реф. доменов", metrics.refdomains, thresholds.min_refdomains),
    ]
    for name, value, minimum in checks:
        if value is None:
            return Verdict(DonorStatus.UNCHECKED, f"Ahrefs не вернул: {name}")
        if value < minimum:
            return Verdict(DonorStatus.UNSUITABLE, f"{name} {value} ниже {minimum}")
    return None


def is_fresh(refreshed_at: datetime | None, ttl_days: int, *, now: datetime | None = None) -> bool:
    """Данные ещё годны — платить за них второй раз не нужно.

    Пустая отметка означает «не запрашивали», то есть данных нет и их надо
    добрать. Для случая «запрашивали, данных нет» отметка ставится всё равно,
    иначе каждый прогон заново жёг бы юниты на доменах вне индекса.
    """
    if refreshed_at is None:
        return False
    moment = now or datetime.now(UTC)
    return moment - refreshed_at < timedelta(days=ttl_days)
