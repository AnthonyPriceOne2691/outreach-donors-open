"""Разбор мёртвых прогонов: `python -m backend.workers.reaper`.

Отдельный процесс, а не работа внутри сервера или воркера, и на то две
причины. Серверов бывает несколько — каждый вёл бы свой разбор и ставил
бы свою задачу тому же прогону. А воркер, который и умирает, разобрать
собственную смерть не может.

Цикл простой: раз в `POLL_INTERVAL_SEC` спросить базу, кто давно молчит,
и по каждому — Redis: жива ли его задача. Правила живут в ядре
(`features/runs/lifecycle`), здесь только проводка: сессия, очередь,
интервал и то, что процесс не должен падать целиком из-за одного
неудачного прохода.

Третий цикл — повтор передачи лидов продаж (`features/sales/handoff_jobs.retry_pass`):
передачи, которые Kommo не принял, и задачи, потерянные очередью. Своего
контейнера ему не заводим — ему, как и сторожу, нужна сессия раз в несколько минут.
Модуль продаж цикл импортирует сам, при первом проходе: сбой его импорта — сбой
этого цикла (его ловит `sales/loops.own`), а разбор прогонов и сторож идут своим чередом.
Тем же циклом, после продаж, — повтор сделок лидов рекламодателей в Kommo
(`features/lead_kommo/jobs.retry_pass`): шлюз и очередь у них общие с продажами.

Четвёртый и пятый — автоотправка первых писем продаж и автосборка их очереди
(`features/sales/autosend_jobs.tick`, `features/sales/autobuild.tick`) — так же: модуль
продаж — при первом проходе, а тумблеры (`SALES_ENABLED` и `SALES_AUTOSEND`, `SALES_AUTOBUILD`)
цикл смотрит до импорта. Выключенный проход не грузит в разбор ни отправку и почту, ни сборку
с моделью: процесс живёт в тесном пределе памяти, и сломанный импорт выключенного прохода ронял
бы каждый его цикл. Тем же порядком — конвейер «Плана работ» (`features/sales/plan_tick.tick`,
тумблеры `SALES_ENABLED` и `SALES_PLAN`, раз в `SALES_PLAN_PASS_SEC`): прогоны сбора гипотез
плана по очереди, когда письмам не нужен воркер.

Шестой — очереди доноров и рекламодателей, которые отправляются сами
(`workers/send_jobs.autosend_pass`, `features/letters/autosend.py`): рубильник `OUTREACH_AUTOSEND`
проход смотрит сам, а режим включает только человек кнопкой «Отправить очередь». Модуль отправки —
лениво, при первом проходе, как у продаж: сломанный импорт роняет этот цикл, а не процесс.

Седьмой — очередь загрузки обхода (`features/crawl/backlog.feed`): доноров, загруженных списком,
он отдаёт обходчикам по мере того, как те освобождаются. Своего процесса ему не нужно — запрос
к базе и постановка раз в минуту. Модуль очереди — при проходе: он тянет конфиг обхода, а опечатка
в нём роняет только обходчик.

Восьмой — сторож входов и прав (`features/ops/access_watch.watch`): всплеск неудачных входов,
новый админ и смена доступа — в общий канал тревог, раз в `access_watch.INTERVAL_SEC`. Как у
сторожа тишины: своя сессия на проход, неудача прохода — неудача этого цикла, остальные идут.

Письма, отбитые молчащим DNS получателя (`features/letters/dns_return.py`), возвращаются проходом
разбора мёртвых, а не своим циклом: разбор — это он и есть, нужна сессия раз в несколько минут. Реже
прохода, раз в десять минут (`Sparse`); упал возврат — разбор прогонов это не задевает. Тем же
проходом снимаются строки писем лиду без человека, когда все их рубильники выключены
(`workers/lead_letter_jobs.release_pass`): цикл писем лиду тогда в базу не ходит, а лид снова ждёт
человека.

Неудачи проходов продаж — тревога продаж, а не здоровье процесса (`features/sales/loops.own`):
иначе сломанная автосборка делала бы «нездоровым» процесс, где живёт сторож тишины. Зависший
проход продаж по-прежнему виден по отметке своего цикла. Память циклов продаж — тоже модуль
продаж и тоже лениво, первым проходом: сломан её импорт — падают циклы продаж, а не процесс.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import dns.asyncresolver
import dns.resolver
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.config import lead_letters as lead_letters_cfg
from backend.config import outreach as outreach_cfg
from backend.config import redirect as redirect_cfg
from backend.config import reply_kind as reply_kind_cfg
from backend.config import sales as sales_cfg
from backend.config import sales_plan as plan_cfg
from backend.config import storage
from backend.config.startup_checks import check_storage
from backend.features.core import usage_holds
from backend.features.crawl.lifecycle import recover as recover_crawls
from backend.features.ops import access_watch, silence
from backend.features.ops.alarm_feed import Feed
from backend.features.ops.alarms import Alarm
from backend.features.ops.silence import probe_providers
from backend.features.outreach import domain_day
from backend.features.outreach.repository import EVERY_STAGE
from backend.features.runs.lifecycle import Recovery, recover
from backend.features.runs.repository import RunRepository
from backend.shared.logs import setup_logging
from backend.shared.queue import (
    CRAWL_QUEUE_NAME,
    RUN_JOB,
    RUN_JOB_TIMEOUT,
    connection,
    crawl_job_id,
    enqueue_crawl,
    job_alive,
    job_failure,
    runs_queue,
    workers_alive,
)
from backend.workers.ticker import Pass, every

logger = logging.getLogger(__name__)

#: Как часто ходить за мёртвыми. Кратно меньше порога похорон, чтобы
#: между смертью и её признанием прошло не больше пары проходов, и
#: заметно больше удара о жизни, чтобы не будить базу впустую.
POLL_INTERVAL_SEC = 60.0

#: Как часто сторож смотрит на тишину — раз в две минуты. Срок тревоги задан ТЗ и считается
#: от минуты, когда ящик перестал отправлять. Ящик выбыл — тревога ближайшим проходом; ящик
#: молчит — порог `mail_watch.QUIET_MINUTES` (10 мин), пауза между проходами (2 мин), проход,
#: где провайдеры не ответили до таймаутов (Ahrefs 30 с, источник выдачи 60 с), и Telegram
#: (10 с) — в срок с запасом. Проход — счёты по базе; провайдеров он спрашивает реже
#: (`PROVIDERS_INTERVAL_SEC`): медленный опрос попадает в окно тревоги не больше одного раза.
#: «Прошло» и строки журнала — по времени, как при прежнем проходе (`QUIET_SEC`, `JOURNAL`).
WATCHDOG_INTERVAL_SEC = 120.0

#: Как часто сторож спрашивает провайдеров — как до частого прохода: два бесплатных запроса
#: раз в десять минут, между опросами — прежний ответ. Чаще незачем: ключ Ahrefs общий.
PROVIDERS_INTERVAL_SEC = 600.0

#: Как часто — пока провайдер молчит, а тревоги ещё нет (`silence.ProviderWatch.doubtful`):
#: раз в четыре минуты. Сбой на секунды снимает следующий же опрос, долгое молчание за
#: `silence.PROVIDER_DOWN_MINUTES` подтверждают несколько. Не чаще прохода через один:
#: медленный опрос по-прежнему попадает в окно тревоги не больше одного раза. Запросы
#: бесплатные, и общему ключу Ahrefs запрос раз в четыре минуты не помеха.
CONFIRM_INTERVAL_SEC = 240.0

#: Сколько тревоги сторожа не должно быть, прежде чем сказать «прошло»: 20 минут с прохода, где
#: её видели, — как при проходе раз в десять минут и двух проходах без неё. Временем, а не числом
#: проходов (ревью #337): проход стал чаще, а мигание короче 20 минут пары «тревога / прошло» не
#: даёт. Срок тревоги это не задевает: «тревога» — сразу (у «провайдер не отвечает» сама тревога
#: — после подтверждения, `silence.ProviderWatch`).
QUIET_SEC = 1200.0

#: Как часто строка журнала о каждой действующей тревоге — как до частого прохода: раз в десять
#: минут, о новой — сразу (`silence.Journal`).
JOURNAL_INTERVAL_SEC = 600.0

#: Что сторож уже сказал человеку в Telegram — по смене состояния (`ops/alarm_feed.py`). Своё
#: имя — своё сказанное: в этом же процессе говорит лента бота продаж (`notify.BOT_FEED`, без
#: имени). Где смотреть тревогу без своего экрана — «Обзор»: он показывает все тревоги сторожа.
FEED = Feed("watchdog", quiet_sec=QUIET_SEC, screen="Обзор")

#: Строки журнала фонового сторожа — не чаще `JOURNAL_INTERVAL_SEC` о каждой тревоге.
JOURNAL = silence.Journal(every=JOURNAL_INTERVAL_SEC)


@dataclass
class Providers:
    """Ответ провайдеров между опросами: спрашивать не чаще `PROVIDERS_INTERVAL_SEC` (молчание
    без тревоги — `CONFIRM_INTERVAL_SEC`), первый проход процесса — всегда. Часы монотонные:
    перевод системных часов счёт не сбивает."""

    clock: Callable[[], float] = time.monotonic
    asked_at: float | None = None
    answer: Alarm | None = None
    #: Последний `probe` отдал прежний ответ — провайдеров этот проход не спрашивал.
    stale: bool = False

    async def probe(self) -> Alarm | None:
        """Тревога «провайдер не отвечает» — свежая или прежняя, если срок опроса не пришёл."""
        moment = self.clock()
        every = CONFIRM_INTERVAL_SEC if silence.WATCH.doubtful else PROVIDERS_INTERVAL_SEC
        self.stale = self.asked_at is not None and moment - self.asked_at < every
        if not self.stale:
            self.answer, self.asked_at = await probe_providers(), moment
        return self.answer

    @property
    def unseen(self) -> frozenset[str]:
        """Коды, о которых проход не спрашивал: прежний ответ — не наблюдение, и «провайдер не
        отвечает» ленте снимает только свежий опрос (`Feed.tell(…, unseen=…)`, ревью #337)."""
        return frozenset({silence.PROVIDERS_ALARM}) if self.stale else frozenset()


#: Очередь загрузки обхода — раз в минуту: обход донора идёт до часа, а место у обходчика
#: освобождается в любую минуту.
BACKLOG_INTERVAL_SEC = 60.0

#: Интервал сверки даты. Общий захват дня в Redis разрешает один проход за сутки Москвы.
DOMAIN_POLL_SEC = 600.0
DBL_ZONE = "dbl.spamhaus.org."
DBL_LISTED = frozenset(f"127.0.1.{code}" for code in (2, 4, 5, 6, 102, 103, 104, 105, 106))

#: Опрос провайдеров фонового сторожа — с ответом между опросами.
PROVIDERS = Providers()

#: Как часто возвращать письма, отбитые молчащим DNS получателя: запрос к базе, а письмо ждёт
#: полчаса и без того (`dns_return.SETTLE`).
DNS_RETURN_INTERVAL_SEC = 600.0


@dataclass
class Sparse:
    """Дело реже прохода, в котором живёт: не чаще раза в `every` секунд. Часы монотонные."""

    every: float
    clock: Callable[[], float] = time.monotonic
    done_at: float | None = None

    def due(self) -> bool:
        moment = self.clock()
        if self.done_at is not None and moment - self.done_at < self.every:
            return False
        self.done_at = moment
        return True


#: Возврат писем, отбитых молчащим DNS, — в проходе разбора.
DNS_RETURN = Sparse(DNS_RETURN_INTERVAL_SEC)


def _enqueue(run_id: int) -> str | None:
    """Поставить прогону новую задачу. `None` — очередь не ответила.

    Молчание очереди здесь не ошибка процесса: прогон останется
    неразобранным до следующего прохода, и это честнее, чем считать
    его закрытым.
    """
    try:
        return str(runs_queue().enqueue(RUN_JOB, run_id, job_timeout=RUN_JOB_TIMEOUT).id)
    except Exception:
        logger.exception("Разбор: прогон %s продолжить не удалось — очередь не ответила", run_id)
        return None


def _enqueue_crawl(run_id: int) -> str | None:
    """Продолжение обхода — в очередь обходов. `None` — очередь не ответила."""
    try:
        return enqueue_crawl(run_id)
    except Exception:
        logger.exception("Разбор: обход %s продолжить не удалось — очередь не ответила", run_id)
        return None


async def sweep() -> None:
    """Один проход разбора: прогоны Этапа 1 и обходы Этапа 2. Своя сессия
    на проход: процесс живёт сутками, а сессия, живущая столько же, видит
    базу такой, какой она была при её открытии."""
    engine = create_async_engine(storage.DSN)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with factory() as session:
            _told(
                "Разбор прогонов",
                await recover(
                    RunRepository(session), alive=job_alive, enqueue=_enqueue, failure=job_failure
                ),
            )
        async with factory() as session:
            _told(
                "Разбор обходов",
                await recover_crawls(
                    session, alive=job_alive, enqueue=_enqueue_crawl, failure=job_failure
                ),
            )
        await _return_dns_letters(factory)
        await _expire_model_holds(factory)
        await _release_lead_letters(factory)
    finally:
        await engine.dispose()


async def _return_dns_letters(factory: async_sessionmaker[Any]) -> None:
    """Письма, отбитые молчащим DNS получателя, — обратно в работу. Модуль отправки — лениво, как
    у очереди писем: разбор живёт в тесном пределе памяти. Упавший возврат — строка журнала, а не
    неудача разбора: прогоны и обходы он не задевает, следующий проход повторит."""
    if not DNS_RETURN.due():
        return
    try:
        from backend.features.letters import dns_return  # noqa: PLC0415 — лениво, см. выше

        async with factory() as session:
            await dns_return.return_letters(session, now=datetime.now(UTC))
            await session.commit()
    except Exception:
        logger.exception("Разбор: письма с отказом DNS не вернулись — следующий проход повторит")


async def _expire_model_holds(factory: async_sessionmaker[Any]) -> None:
    """Резервы вызовов модели, не закрытые к сроку, — в оценку (`core/usage_holds.expire`, 28.11.2026):
    процесс упал посреди вызова или не записал расчёт. Это тоже разбор мёртвых — каждый проход.
    Упал перевод — строка журнала, а не неудача разбора: резерв и так в расходе, следующий проход
    повторит."""
    try:
        async with factory() as session:
            await usage_holds.expire(session, now=datetime.now(UTC))
            await session.commit()
    except Exception:
        logger.exception("Разбор: резервы вызовов модели не переведены в оценку — повторит проход")


async def _release_lead_letters(factory: async_sessionmaker[Any]) -> None:
    """Все рубильники писем лиду выключены — строки, которые ещё ведут лида, снимаются без писем и
    почты (`lead_letter_jobs.release_pass`): один вопрос к базе, есть ли такие. Хоть один включён —
    снимает сам проход писем. Упало снятие — строка журнала, а не неудача разбора."""
    if lead_letters_cfg.any_enabled():
        return
    try:
        from backend.workers.lead_letter_jobs import release_pass  # noqa: PLC0415 — лениво

        await release_pass(factory)
    except Exception:
        logger.exception("Разбор: строки писем лиду не сняты — следующий проход повторит")


def _told(what: str, outcome: Recovery) -> None:
    """Строка журнала — только если проход что-то сделал или не выяснил."""
    if outcome.resumed or outcome.stopped or outcome.unknown:
        logger.info("%s: %s", what, outcome.as_report)


async def watch() -> None:
    """Один проход сторожа тишины.

    Живёт в этом же процессе, а не в своём: сторож ничего не чинит
    и никого не будит — ему нужна только сессия раз в несколько минут.
    Отдельный процесс ради одного запроса к базе — это ещё один
    контейнер, который однажды не поднимется, и тогда молчать будет
    уже сам сторож.

    Сессия — только на чтение тревог. Опрос провайдеров и лента тревог
    (Telegram, Redis) идут после её закрытия: при открытой транзакции
    соединение висело бы «idle in transaction» на время чужих ответов.

    Ответы Ahrefs и Hunter из опроса ложатся в снимки второй, короткой сессией —
    после сети и после ленты: сказанное не ждёт записи, а сбой записи его не
    съедает (`ops/silence.keep_heard`, 16.10.2026). Свежими снимки держит
    именно этот проход.
    """
    engine = create_async_engine(storage.DSN)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with factory() as session:
            # Фоновый проход — все этапы: тревоги идут владельцу в Telegram, а не на экран
            # учётки (этапы видимости — `EVERY_STAGE` явно, ревью продаж к #304).
            found = await silence.alarms(session, stages=EVERY_STAGE)
        told = await silence.with_providers(found, probe=PROVIDERS.probe, journal=JOURNAL)
        await FEED.tell(told, unseen=PROVIDERS.unseen)
        async with factory() as session:
            if await silence.keep_heard(session):
                await session.commit()
    finally:
        await engine.dispose()


async def _listed_domains(domains: tuple[str, ...]) -> list[str]:
    """Проверить полные имена в DBL. Служебный ответ и сбой DNS оставляют проход неуспешным."""
    listed: list[str] = []
    for domain in domains:
        try:
            answer = await dns.asyncresolver.resolve(f"{domain}.{DBL_ZONE}", "A", lifetime=5.0)
        except dns.resolver.NXDOMAIN:
            continue
        codes = {str(record) for record in answer}
        if not codes or not codes <= DBL_LISTED:
            raise domain_day.DayError("Источник DBL не подтвердил результат проверки")
        listed.append(domain)
    return listed


async def check_domains() -> None:
    """Проверить домены за московский день, освободив соединение с базой до опроса DNS."""
    engine = create_async_engine(storage.DSN)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with factory() as session:

            async def check(domains: tuple[str, ...]) -> list[str]:
                await session.rollback()
                return await _listed_domains(domains)

            with connection() as redis:
                report = await domain_day.run_once(
                    session,
                    check,
                    redis=redis,
                    now=datetime.now(UTC),
                )
    finally:
        await engine.dispose()
    if report.state != "done":
        logger.warning(
            "Проверка доменов за %s не завершена (%s)", report.day, report.error or report.state
        )
    elif not report.repeated:
        logger.info(
            "Проверка доменов за %s завершена, проверено %d, в DBL %d",
            report.day,
            len(report.domains),
            len(report.listed or ()),
        )


async def feed_backlog() -> None:
    """Проход очереди загрузки: свободным обходчикам — доноров, загруженных списком.

    Обходчиков не знаем (очередь не ответила) или их нет — проход пропускается: поставить
    некому, а постановка завела бы строки обходов, которых никто не возьмёт.
    """
    workers = await asyncio.to_thread(workers_alive, queue=CRAWL_QUEUE_NAME)
    if not workers:
        return
    # Лениво: очередь загрузки тянет конфиг обхода (`config/crawl.py`), а опечатка в нём роняет
    # только обходчик (`tests/test_crawl_config_isolation.py`) — здесь только этот проход.
    from backend.features.crawl import backlog  # noqa: PLC0415 — лениво, см. выше

    engine = create_async_engine(storage.DSN)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with factory() as session:
            await backlog.feed(session, workers=workers, enqueue=enqueue_crawl, job_id=crawl_job_id)
            await session.commit()
    finally:
        await engine.dispose()


async def retry_handoffs() -> None:
    """Проход повторов передачи лидов продаж, затем — сделок лидов рекламодателей в Kommo. Импорт
    модулей — здесь, а не при загрузке процесса: упадёт он — упадёт этот цикл, а не весь разбор.
    Сбой прохода продаж повтор сделок рекламодателей не держит: он идёт и тогда."""
    from backend.features.lead_kommo.jobs import retry_pass as lead_kommo_pass  # noqa: PLC0415
    from backend.features.sales.handoff_jobs import retry_pass  # noqa: PLC0415 — лениво

    try:
        await retry_pass()
    finally:
        await lead_kommo_pass()


async def autosend() -> None:
    """Проход автоотправки первых писем продаж. Тумблеры — до импорта: выключенный проход модуль
    продаж не грузит. Импорт — здесь, как у повтора передачи: упадёт он — упадёт этот цикл, а не
    весь разбор."""
    if not (sales_cfg.ENABLED and sales_cfg.AUTOSEND):
        return
    from backend.features.sales.autosend_jobs import tick  # noqa: PLC0415 — лениво

    await tick()


async def autobuild() -> None:
    """Проход автосборки очереди продаж — тем же порядком, что автоотправка."""
    if not (sales_cfg.ENABLED and sales_cfg.AUTOBUILD):
        return
    from backend.features.sales.autobuild import tick  # noqa: PLC0415 — лениво

    await tick()


async def plan_conveyor() -> None:
    """Проход конвейера «Плана работ» — тем же порядком, что автосборка: тумблеры до импорта."""
    if not (sales_cfg.ENABLED and plan_cfg.ENABLED):
        return
    from backend.features.sales.plan_tick import tick  # noqa: PLC0415 — лениво

    await tick()


async def queue_autosend() -> None:
    """Проход очередей доноров и рекламодателей, которые отправляются сами. Рубильник — до
    импорта: выключенный проход не грузит ни отправку, ни почту.

    Тем же циклом — письма на адрес из ответа рекламодателя (`workers/redirect_jobs.py`, 16.11.2026):
    тоже первые письма без человека, в рабочие часы получателя. Рубильник свой
    (`OUTREACH_LEAD_REDIRECT`), загрузка — так же лениво; упал проход очереди — переадресация
    всё равно идёт."""
    try:
        if outreach_cfg.AUTOSEND:
            from backend.workers.send_jobs import autosend_pass  # noqa: PLC0415 — лениво

            await autosend_pass()
    finally:
        if redirect_cfg.ENABLED:
            from backend.workers.redirect_jobs import redirect_pass  # noqa: PLC0415 — лениво

            await redirect_pass()


async def reply_kind() -> None:
    """Проход вида ответа рекламодателя (`workers/reply_kind_jobs.py`, 01.12.2026): рубильник
    (`OUTREACH_ADVERTISER_REPLY_KIND`) — до импорта, выключенный проход не грузит клиента модели."""
    if not reply_kind_cfg.ENABLED:
        return
    from backend.workers.reply_kind_jobs import run_pass  # noqa: PLC0415 — лениво

    await run_pass()


async def lead_letters() -> None:
    """Проход писем лиду рекламодателя без человека (`workers/lead_letter_jobs.py`, 02.12.2026):
    рубильники (`OUTREACH_ADVERTISER_CLARIFY`, `_REMINDER`, `_EMPTY_ASK`) — до импорта, все
    выключены — цикл не грузит ни почту, ни базу: строки, которые ещё ведут лида, снимает разбор
    (`_release_lead_letters`)."""
    if not lead_letters_cfg.any_enabled():
        return
    from backend.workers.lead_letter_jobs import run_pass  # noqa: PLC0415 — лениво

    await run_pass()


async def _sales_loop(interval: float, work: Pass, name: str) -> None:
    """Цикл продаж: неудачи прохода — тревога продаж, а не здоровье процесса (`sales/loops.own`).
    Память цикла — модуль продаж, лениво, первым проходом и одна на цикл: сломан его импорт —
    неудача этого цикла (её ловит `every`). Импорт до `every` вылетел бы из `gather` и уронил бы
    процесс целиком."""
    owned: list[Pass] = []

    async def owned_pass() -> None:
        if not owned:
            from backend.features.sales.loops import own  # noqa: PLC0415 — лениво

            owned.append(own(work, name))
        await owned[0]()

    await every(interval, owned_pass, name=name)


async def _loops() -> None:
    """Проходы с разными интервалами в одном процессе. Падение
    одного не должно останавливать другие — этим занимается `every`."""
    await asyncio.gather(
        every(POLL_INTERVAL_SEC, sweep, name="Разбор мёртвых прогонов"),
        every(WATCHDOG_INTERVAL_SEC, watch, name="Сторож тишины"),
        every(access_watch.INTERVAL_SEC, access_watch.watch, name="Сторож входов и прав"),
        every(BACKLOG_INTERVAL_SEC, feed_backlog, name="Очередь загрузки обхода"),
        _sales_loop(sales_cfg.HANDOFF_PASS_SEC, retry_handoffs, "Повтор передачи лидов продаж"),
        _sales_loop(sales_cfg.AUTOSEND_PASS_SEC, autosend, "Автоотправка писем продаж"),
        _sales_loop(sales_cfg.AUTOBUILD_PASS_SEC, autobuild, "Автосборка очереди продаж"),
        _sales_loop(plan_cfg.PASS_SEC, plan_conveyor, "Конвейер плана работ"),
        every(outreach_cfg.AUTOSEND_PASS_SEC, queue_autosend, name="Очередь писем уходит сама"),
        every(reply_kind_cfg.PASS_SEC, reply_kind, name="Вид ответа рекламодателя"),
        every(lead_letters_cfg.PASS_SEC, lead_letters, name="Письма лиду без человека"),
        every(DOMAIN_POLL_SEC, check_domains, name="Проверка доменов рассылки"),
    )


def main() -> None:
    setup_logging()
    check_storage()
    asyncio.run(_loops())


if __name__ == "__main__":
    main()
