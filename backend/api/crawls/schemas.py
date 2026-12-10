"""Что уходит и приходит по маршрутам обходов Этапа 2."""

from __future__ import annotations

from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, Field, field_validator
from pydantic_core import PydanticCustomError

from backend.config import crawl as crawl_cfg
from backend.features.ahrefs.units import MIN_REQUEST_UNITS, UNITS_DR_SCREEN
from backend.features.core.domain import CrawlOutcome, CrawlStatus, PriceSource, StopReason
from backend.features.crawl.always_view import DonorDepth
from backend.features.crawl.board import CrawlLine, DonorLine, QueueState
from backend.features.crawl.night import NightLine
from backend.shared.crawl_marks import Held

#: Сколько доноров ставится одним нажатием. У обходчика один донор, обход — до
#: часа: полсотни доноров — это часы очереди, и больше за раз человек осознанно
#: не выбирает. Число обходчиков — в ответе (`workers`), а не здесь: его задаёт
#: выкатка (`CRAWL_WORKERS`), и экран не держит своей копии.
MAX_HOSTS = 50


class CrawlCeilings(BaseModel):
    """Потолки обхода донора, кроме страниц (`max_pages` — полем рядом): попытки, время
    и пауза между страницами. Числами настроек (`config/crawl.py`), а не копией в экране:
    значок обхода называет потолок, в который упёрся обход, «i» панели — все.

    Модель берёт числа сама, поэтому их несёт любая строка обхода — и в ответе
    «Приёмки по донорам», который собирается своим маршрутом.
    """

    max_attempts: int = Field(default_factory=lambda: crawl_cfg.MAX_ATTEMPTS_PER_DONOR)
    max_seconds: float = Field(default_factory=lambda: crawl_cfg.MAX_SECONDS_PER_DONOR)
    #: Наша пауза между страницами, с: меньше не ждём, что бы ни просил сайт.
    delay_sec: float = Field(default_factory=lambda: crawl_cfg.DELAY_SEC)
    #: Больше этой паузы не ждём, даже если сайт просит.
    max_delay_sec: float = Field(default_factory=lambda: crawl_cfg.MAX_DELAY_SEC)


class QueuePlace(BaseModel):
    """Где ждёт обход в очереди: сколько обходчиков занято из скольких и сколько ждущих
    обходов перед ним (29.10.2026: «в очереди» не говорило, когда обход начнётся).
    Только у обхода в очереди; у идущего и законченного — пусто."""

    #: Обходов идёт — занятых обходчиков.
    busy: int
    #: Сколько обходчиков слушает очередь; `None` — не спросили, 0 — некому взять.
    workers: int | None = None
    #: Ждущих обходов перед ним; `None` — места нет (его как раз берёт обходчик или очередь
    #: не спросили).
    ahead: int | None = None
    #: Сколько свободных обходчиков держит сторож нагрузки — машина занята
    #: (`workers/load_gate.py`) — и почему; `None` — не спросили. Иначе свободный обходчик
    #: при занятой машине читался бы «вот-вот начнётся», а обход ждал бы нагрузку.
    held: int | None = None
    held_reason: str | None = None

    @classmethod
    def of(
        cls,
        line: CrawlLine,
        queue: QueueState | None,
        workers: int | None,
        held: Held | None = None,
    ) -> QueuePlace | None:
        if queue is None or line.status is not CrawlStatus.QUEUED:
            return None
        return cls(
            busy=queue.busy,
            workers=workers,
            ahead=queue.ahead.get(line.id),
            held=None if held is None else held.count,
            held_reason=None if held is None else held.words,
        )


class CrawlRow(CrawlCeilings):
    """Один обход: где он и чем кончился. `max_pages` — потолок, к которому
    идёт ход «340 из 1000»."""

    id: int
    host: str
    status: CrawlStatus
    outcome: CrawlOutcome | None = None
    stop_reason: StopReason | None = None
    pages: int
    max_pages: int
    articles: int
    links: int | None = None
    resumes: int
    requested_by: str | None = None
    created_at: datetime
    finished_at: datetime | None = None
    #: Почему обход стоит, продолжен или остановлен — словами человека.
    reason: str | None = None
    #: Доля закрытых страниц от всех запросов обхода, 0…1; пусто — не мерили
    #: (обход идёт или записан до замера). `requests` — сколько запросов за ней.
    blocked_share: float | None = None
    requests: int | None = None
    #: Доля 403/429/5xx/таймаут за последние `window` запросов — мера здоровья ТЗ.
    failure_share: float | None = None
    window: int | None = None
    #: Чего каскаду не хватило — уровень обхода → словами (`fetch.Degradation`).
    degradation: dict[str, str] = Field(default_factory=dict)
    #: Почему кончился — из отчёта законченного обхода; у идущего и у записанного до
    #: отчёта пусто. Откуда брались адреса: `sitemap`, `links` или `sitemap+links`.
    source: str | None = None
    #: Дочитана ли карта сайта: `False` — «больше адресов нет» сказано по неполной карте.
    sitemap_complete: bool | None = None
    #: Пауза, которую просит robots.txt сайта, с; пусто — не просит.
    crawl_delay: float | None = None
    #: Сколько обход шёл, с, вместе с продолжениями.
    elapsed_sec: float | None = None
    #: Свой срок обхода, с, если он его записал; пусто — срок общий (`max_seconds`).
    time_budget_sec: float | None = None
    #: Место в очереди — у ждущего обхода, если маршрут спросил очередь.
    place: QueuePlace | None = None
    #: Глубокий обход (`crawl/deep.py`): `max_pages` тогда — его свой потолок.
    deep: bool = False

    @classmethod
    def of(
        cls,
        line: CrawlLine,
        *,
        max_pages: int,
        queue: QueueState | None = None,
        workers: int | None = None,
        held: Held | None = None,
    ) -> CrawlRow:
        return cls(
            id=line.id,
            host=line.host,
            status=line.status,
            outcome=line.outcome,
            stop_reason=line.stop_reason,
            pages=line.pages,
            max_pages=line.max_pages or max_pages,
            articles=line.articles,
            links=line.links,
            resumes=line.resumes,
            requested_by=line.requested_by,
            created_at=line.created_at,
            finished_at=line.finished_at,
            reason=line.reason,
            blocked_share=line.blocked_share,
            requests=line.requests,
            failure_share=line.failure_share,
            window=line.window,
            degradation=line.degradation,
            source=line.source,
            sitemap_complete=line.sitemap_complete,
            crawl_delay=line.crawl_delay,
            elapsed_sec=line.elapsed_sec,
            time_budget_sec=line.time_budget_sec,
            place=QueuePlace.of(line, queue, workers, held),
            deep=line.max_pages is not None,
        )


class DonorDepthView(BaseModel):
    """Донор в обходе 24/7 (`crawl/always_view.py`): страниц и частей цепочки, сколько её страниц
    несут платную ссылку («на `selling_pages` из `pages`»; не считали — пусто) и их доля, % (после
    первых 10 000, иначе пусто), пометка «мало рекламодателей» и кто её решил — `auto` по порогу,
    `human` руками (и пометил, и снял: тогда `weak` ложь), пусто — порог не пометил; пройден ли сайт
    до конца и идёт ли его часть сейчас. `note` — строка для «i» донора, если судья читает не всю
    цепочку (потолок ссылок в памяти: находки старых частей заморожены); иначе пусто."""

    pages: int
    parts: int
    selling_pages: int | None = None
    yield_pct: float | None = None
    weak: bool
    weak_by: Literal["auto", "human"] | None = None
    exhausted: bool
    running: bool
    note: str | None = None

    @classmethod
    def of(cls, depth: DonorDepth) -> DonorDepthView:
        return cls(
            pages=depth.pages,
            parts=depth.parts,
            selling_pages=depth.selling_pages,
            yield_pct=depth.yield_pct,
            weak=depth.weak,
            weak_by="auto" if depth.weak_by == "auto" else "human" if depth.weak_by else None,
            exhausted=depth.exhausted,
            running=depth.running,
            note=depth.note,
        )


class DonorRow(BaseModel):
    """Донор, которого можно обойти: цена — основание, обход — что о нём знаем.
    Валюта — рядом с ценой, источник — из ответа или вручную. `depth` — донор в обходе 24/7:
    у вкладки «Обход доноров»; у панели и у донора, которого обход 24/7 не трогал, — пусто."""

    host: str
    price: float | None = None
    priced_at: datetime | None = None
    crawl: CrawlRow | None = None
    currency: str | None = None
    source: PriceSource | None = None
    #: Цена в сроке (`fresh`), старше срока (`stale`) или нет (`none`) — у вкладки «Обход
    #: доноров»; у панели — пусто: там только доноры со свежей ценой.
    price_state: Literal["fresh", "stale", "none"] | None = None
    depth: DonorDepthView | None = None

    @classmethod
    def of(
        cls,
        line: DonorLine,
        *,
        max_pages: int,
        queue: QueueState | None = None,
        workers: int | None = None,
        held: Held | None = None,
        depth: DonorDepth | None = None,
    ) -> DonorRow:
        crawl = line.crawl
        return cls(
            host=line.host,
            price=float(line.price) if line.price is not None else None,
            priced_at=line.priced_at,
            crawl=(
                CrawlRow.of(crawl, max_pages=max_pages, queue=queue, workers=workers, held=held)
                if crawl
                else None
            ),
            currency=line.currency,
            source=line.source,
            price_state=line.price_state,
            depth=None if depth is None else DonorDepthView.of(depth),
        )


class TargetsView(CrawlCeilings):
    """Кого можно обойти и кого нельзя — числами и словами, что делать. Потолки обхода —
    для «i» панели: она называет их и тогда, когда строк обходов нет."""

    donors: list[DonorRow]
    no_price: int
    stale_price: int
    supplier: int
    notes: list[str] = Field(default_factory=list)
    max_pages: int
    #: Сколько обходчиков слушает очередь. `None` — не спросили; 0 — поставленное
    #: никто не возьмёт.
    workers: int | None = None
    #: Сколько из них сторож нагрузки держит без работы — машина занята
    #: (`workers/load_gate.py`) — и почему, словами самой свежей отметки. `None` — не спросили.
    held: int | None = None
    held_reason: str | None = None
    #: Мера здоровья ТЗ — окно и пороги: экран называет их в пояснении панели, а не
    #: держит свою копию чисел.
    health_window: int | None = None
    slow_down_share: float | None = None
    stop_share: float | None = None
    #: Потолок срока сайту с долгой паузой (`crawl/pace.py`), с: «i» панели называет его
    #: рядом с общим сроком.
    max_seconds_slow: float | None = None


class CrawlsView(BaseModel):
    rows: list[CrawlRow]
    active: int
    workers: int | None = None
    #: Сколько обходчиков держит сторож нагрузки и почему — как у `TargetsView`.
    held: int | None = None
    held_reason: str | None = None
    #: Обходов в журнале всего — для страниц журнала обходов; `None` — не считали.
    total: int | None = None


class LaunchBody(BaseModel):
    """Кого обойти: домены из списка доноров со свежей ценой."""

    hosts: list[str] = Field(min_length=1)

    @field_validator("hosts")
    @classmethod
    def _not_too_many(cls, hosts: list[str]) -> list[str]:
        if len(hosts) > MAX_HOSTS:
            raise PydanticCustomError(
                "too_many_hosts",
                f"За раз ставим не больше {MAX_HOSTS} доноров, выбрано {len(hosts)}: "
                "у обходчика один донор, обход — до часа, остальные ждут в очереди",
            )
        return hosts


class LaunchResult(BaseModel):
    """Что поставлено, что уже шло, что не принято и почему."""

    queued: dict[str, int]
    busy: list[str]
    failed: list[str]
    refused: dict[str, str]
    workers: int | None = None


class DeepRules(BaseModel):
    """Глубокий обход (`crawl/deep.py`) числами сервера — для подтверждения и «i»: сколько
    страниц, сколько разом, что уже идёт и ждёт, и сколько это обычно занимает."""

    max_pages: int
    max_running: int
    #: Идут и ждут обходчика сейчас.
    going: int
    #: Ждут в очереди загрузки.
    waiting: int
    #: Сколько обычно идёт один такой обход, с, и сколько может идти самое большее.
    typical_sec: float
    max_seconds: float
    #: Цена DR новых доменов, юнитов: за домен и самое меньшее за запрос (`crawl/big_sites.py`).
    dr_units: int = UNITS_DR_SCREEN
    dr_min_units: int = MIN_REQUEST_UNITS


class DeepResult(BaseModel):
    """Что вышло из «Обойти заново»: встали в очередь загрузки, уже шли, не приняты и почему."""

    asked: int
    backlog: int
    busy: list[str]
    refused: dict[str, str]
    rules: DeepRules


class NightRow(BaseModel):
    """Последний ночной круг (`crawl/night.py`): что считали, что вышло и что осталось."""

    night: date
    #: `running`, `done`, `missed` или `failed`.
    status: str
    started_at: datetime | None = None
    #: После этого часа новые обходы круга не выдаются.
    issue_until: datetime | None = None
    finished_at: datetime | None = None
    #: Почему круг не шёл — словами.
    note: str | None = None
    #: Поставлено в круг, ушло обходчикам, снято по сроку.
    taken: int
    given: int
    dropped: int
    #: Идут и ждут сейчас: у законченного круга — ноль.
    going: int
    waiting: int
    #: Расчёт: из чего вышло и сколько не поместилось. Нет — расчёта не было.
    workers: int | None = None
    slots: int | None = None
    typical_sec: float | None = None
    longest_sec: float | None = None
    estimate_sec: float | None = None
    donors: int | None = None
    left_out: int | None = None
    rested: int | None = None
    #: Доноров-каталогов, которых круг отложил (`targets.choose`, `skip_catalogs`); у круга,
    #: посчитанного до 11.11.2026, числа нет.
    catalogs: int | None = None
    ranks: dict[str, int] = Field(default_factory=dict)

    @classmethod
    def of(cls, line: NightLine) -> NightRow:
        row, facts = line.row, line.row.plan or {}
        return cls(
            night=row.night,
            status=row.status,
            started_at=row.started_at,
            issue_until=row.issue_until,
            finished_at=row.finished_at,
            note=row.note,
            taken=row.taken,
            given=line.given,
            dropped=row.dropped,
            going=line.going,
            waiting=line.waiting,
            workers=facts.get("workers"),
            slots=facts.get("slots"),
            typical_sec=facts.get("typical_sec"),
            longest_sec=facts.get("longest_sec"),
            estimate_sec=facts.get("estimate_sec"),
            donors=facts.get("donors"),
            left_out=facts.get("left_out"),
            rested=facts.get("rested"),
            catalogs=facts.get("catalogs"),
            ranks=facts.get("ranks", {}),
        )


class NightView(BaseModel):
    """Ночной обход одной строкой вкладки: включён ли, какое окно и последний круг."""

    enabled: bool
    window_sec: float
    last: NightRow | None = None
