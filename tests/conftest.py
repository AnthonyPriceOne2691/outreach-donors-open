"""Оснастка тестов, которым нужна настоящая база.

Ядро тестируется без сети и без сервера — так записано в конституции, и сотня
тестов идёт за две десятых секунды. Репозиторий исключение по существу:
проверять запрос к базе на подделке значит проверять подделку.

База настоящая, но отдельная — `outreach_test_<хэш корня дерева>`, своя
у каждого дерева (`git worktree`). Каждый тест работает во внешней транзакции,
которая откатывается: тесты не видят следов друг друга и не зависят от порядка.

Про циклы событий. Схема поднимается один раз собственным `asyncio.run`, а не
асинхронной фикстурой уровня сессии: соединение asyncpg привязано к тому циклу,
в котором создано, а каждому тесту достаётся свой. Движок поэтому тоже
пофункциональный.

Схему поднимает **`alembic upgrade head`, а не `create_all`**. Разница не
стилистическая: `create_all` строит базу по моделям, то есть проверяет модели
сами собой, а в прод едет цепочка миграций — единственный шаг развёртывания,
который до этого не исполнялся ни разу. Расхождение между моделями и цепочкой
при `create_all` невидимо: тесты зелёные, а `upgrade head` на чистой базе даёт
не ту схему. Поэтому здесь ровно та команда, что и в проде, и на пустой схеме.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import socket
import subprocess
import sys
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from backend.api import deps
from backend.api.app import create_app
from backend.api.watchdog import routes as watchdog_routes
from backend.config import outreach as outreach_cfg
from backend.config.topics import TopicMode
from backend.features.access import sessions
from backend.features.access.attempts import LoginAttempts
from backend.features.access.repository import AccessRepository
from backend.features.contacts.mx import MailRoute
from backend.features.core import (
    llm_caps,
    models,  # noqa: F401  — регистрирует таблицы
    usage,
    usage_holds,
)
from backend.features.core.domain import (
    ContactSource,
    DonorStatus,
    SenderStatus,
    Stage,
    UserRole,
)
from backend.features.core.models.access import UserModel
from backend.features.core.models.domain import DomainModel
from backend.features.core.models.donor import ContactModel, DonorModel
from backend.features.core.models.outreach import SenderModel
from backend.features.letters import recipient_dns
from backend.features.ops import funds_watch, hunter_watch, key_watch, model_watch, silence
from backend.features.serp import funds
from backend.shared import llm_marks, llm_spend
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import RedisError
from sqlalchemy import make_url, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import (
    AsyncConnection,
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

_ROOT = Path(__file__).resolve().parent.parent

#: Переменные, которыми git привязывает команду к репозиторию, — на случай,
#: если сам git не ответил (`git rev-parse --local-env-vars`, git 2.52).
_GIT_BINDING_FALLBACK = (
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_CONFIG",
    "GIT_CONFIG_COUNT",
    "GIT_CONFIG_PARAMETERS",
    "GIT_DIR",
    "GIT_GRAFT_FILE",
    "GIT_IMPLICIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_NO_REPLACE_OBJECTS",
    "GIT_OBJECT_DIRECTORY",
    "GIT_PREFIX",
    "GIT_REPLACE_REF_BASE",
    "GIT_SHALLOW_FILE",
    "GIT_WORK_TREE",
)
from tests.model_bills import (  # noqa: F401 — тесты берут помощников счёта и из conftest
    HoldBook,
    billed,
    held,
    model_fact,
    model_row_outside_the_call,
    spent_row,
)


def git_binding() -> tuple[str, ...]:
    """Имена переменных, привязывающих git к репозиторию, — у самого git."""
    try:
        listed = subprocess.run(
            ["git", "rev-parse", "--local-env-vars"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.split()
    except (OSError, subprocess.CalledProcessError) as exc:
        logging.getLogger(__name__).warning(
            "git не назвал свои переменные привязки (%s) — беру запасной список", exc
        )
        return _GIT_BINDING_FALLBACK
    return tuple(sorted(set(listed) | set(_GIT_BINDING_FALLBACK)))


def drop_git_binding(environ: dict[str, str] | os._Environ[str]) -> list[str]:
    """Убрать из окружения привязку git к репозиторию. Возвращает, что убрано.

    **Тесты зовут git во временных папках** (гейт публичного репозитория
    собирает там свой `git init` и `git add -A`) и должны попадать в эти
    папки, а не в наш репозиторий. Хук перед пушем из связанного дерева
    (`git worktree`) получает от git абсолютный `GIT_DIR` — из основной копии
    не получает никакого, — и тесты, запущенные хуком, унаследовали бы его.
    24.09.2026 так и вышло: `git init` во временной папке переинициализировал
    настоящий репозиторий (`core.bare = true` — основная копия перестала быть
    рабочей), а `git add -A` заменил индекс дерева одним файлом из теста.
    Хук теперь сбрасывает эти переменные сам; здесь — второй рубеж для
    любого другого запуска.
    """
    dropped = [name for name in git_binding() if name in environ]
    for name in dropped:
        del environ[name]
    return dropped


# До любого теста и любой фикстуры: оснастка ниже сама зовёт подпроцессы.
drop_git_binding(os.environ)


def own_test_dsn(root: Path) -> str:
    """Тестовая база этого дерева: `outreach_test_<хэш его корня>`.

    Прогон начинается со сноса схемы (`_empty_the_database`), а деревьев
    у репозитория несколько — задача на дерево, сессии рядом. С одной базой
    на всех прогон в одном дереве сносил схему под прогоном в другом:
    01.10.2026 pre-push дал «20 failed, 1 error», а в тишине тот же набор
    был зелёным. `TEST_STORAGE_DSN` по-прежнему перекрывает (так в CI).
    Базы удалённых деревьев остаются на сервере: найти — `\\l outreach_test_*`
    в psql, снести — `DROP DATABASE`.

    Процессы pytest-xdist (`pytest -n 4`, так в CI) — ещё одна грань того же:
    у каждого своя база, `worker_dsn` дописывает к имени суффикс процесса —
    в CI `outreach_test_gw0`, `…_gw1`. Каждый процесс сносит и мигрирует только
    свою; с общей базой первый же процесс снёс бы схему под тремя остальными.
    Без xdist (`PYTEST_XDIST_WORKER` не задан) имя прежнее. Контроллер xdist
    тестов не исполняет и базу не трогает.
    """
    digest = hashlib.sha256(str(root).encode("utf-8")).hexdigest()[:10]
    return f"postgresql+asyncpg://outreach:outreach@localhost:5442/outreach_test_{digest}"


def worker_dsn(dsn: str, worker: str | None) -> str:
    """База процесса xdist: `<база>_<gw0|gw1|…>`; вне xdist — та же `dsn`."""
    if not worker:
        return dsn
    url = make_url(dsn)
    return url.set(database=f"{url.database}_{worker}").render_as_string(hide_password=False)


TEST_DSN = worker_dsn(
    os.getenv("TEST_STORAGE_DSN") or own_test_dsn(_ROOT), os.getenv("PYTEST_XDIST_WORKER")
)

#: Короткий текст из байтов остаётся в имени параметра как есть: он и читается.
ID_TEXT_BYTES = 40


def pytest_make_parametrize_id(val: object, argname: str) -> str | None:
    """Имя параметра из байтов — именем аргумента, кроме короткого текста.

    Своё имя pytest строит из самих байтов, а пакет, собранный кодом (zip у DOCX
    и XLSX, книга openpyxl), несёт время сборки. Потоки xdist импортируют модуль
    в разные секунды, собирают тесты под разными именами, и прогон падает целиком:
    «Different tests were collected». Одинаковые имена pytest различает номером
    по порядку, а порядок у всех потоков один.
    """
    if not isinstance(val, bytes):
        return None
    short_text = val.isascii() and len(val) <= ID_TEXT_BYTES and val.decode("ascii").isprintable()
    return None if short_text else argname


async def _database_exists(conn: AsyncConnection, name: str | None) -> bool:
    found = await conn.scalar(
        text("SELECT 1 FROM pg_database WHERE datname = :name"), {"name": name}
    )
    return bool(found)


async def _ensure_the_database() -> None:
    """Базы ещё нет — создать: у нового дерева её не бывает."""
    url = make_url(TEST_DSN)
    engine = create_async_engine(url.set(database="postgres"), isolation_level="AUTOCOMMIT")
    try:
        async with engine.connect() as conn:
            if await _database_exists(conn, url.database):
                return
            try:
                await conn.execute(text(f'CREATE DATABASE "{url.database}"'))
            except DBAPIError:
                # Её завёл соседний прогон между проверкой и созданием. Код ошибки
                # не сверяем: проигравший точно в ту же секунду получает 23505
                # (уникальный индекс pg_database), чуть позже — 42P04. Решает
                # сама база: есть — идём дальше, нет — отказ настоящий.
                if not await _database_exists(conn, url.database):
                    raise
                logging.getLogger(__name__).info(
                    "тестовая база %s уже заведена соседним прогоном", url.database
                )
    finally:
        await engine.dispose()


async def _empty_the_database() -> None:
    """Снести схему целиком, включая `alembic_version`.

    `drop_all` по моделям оставил бы таблицы, которых в моделях уже нет, и
    отметку о последней миграции — то есть база была бы не чистой, а
    «как сложилось». Ровно этот класс прячет миграцию, которая не доезжает
    с нуля, но проходит на дев-базе.
    """
    engine = create_async_engine(TEST_DSN, isolation_level="AUTOCOMMIT")
    try:
        async with engine.connect() as conn:
            await conn.execute(text("DROP SCHEMA public CASCADE"))
            await conn.execute(text("CREATE SCHEMA public"))
    finally:
        await engine.dispose()


def _migrate_to_head() -> None:
    """Та же команда, что и в проде, тем же способом получения адреса базы."""
    env = {**os.environ, "STORAGE_DSN": TEST_DSN}
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,  # разбираем код сами: нужно своё сообщение, а не CalledProcessError
    )
    if result.returncode != 0:
        raise RuntimeError(
            "alembic upgrade head не прошёл на чистой базе — это отказ развёртывания, "
            f"а не теста.\n{result.stdout}\n{result.stderr}"
        )


@pytest.fixture(scope="session", autouse=True)
def _schema() -> None:
    """Схема создаётся один раз на прогон, в своём цикле событий."""
    asyncio.run(_ensure_the_database())
    asyncio.run(_empty_the_database())
    _migrate_to_head()


@pytest.fixture
async def engine() -> AsyncIterator[AsyncEngine]:
    eng = create_async_engine(TEST_DSN)
    yield eng
    await eng.dispose()


@pytest.fixture
async def session(engine: AsyncEngine) -> AsyncIterator[AsyncSession]:
    """Сессия во внешней транзакции. Тест может коммитить внутри — откатывается
    внешняя, и база остаётся чистой."""
    connection = await engine.connect()
    transaction = await connection.begin()
    factory = async_sessionmaker(bind=connection, expire_on_commit=False)
    async with factory() as s:
        yield s
    await transaction.rollback()
    await connection.close()


# --- оснастка веб-слоя ---
#
# Приложение поднимается в памяти, без сети и без сервера: запрос идёт прямо
# в ASGI. Базу оно берёт ту же, что и остальные тесты, — через подмену
# зависимости: иначе маршрут писал бы в настоящую базу разработчика, а тест
# не видел бы записанного.


@pytest.fixture(autouse=True)
def _no_waiting_between_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    """Повторы проверяются числом попыток, а не часами.

    Паузы между попытками растут по степени двойки; с настоящими
    паузами набор тестов идёт минуту вместо секунды, и первым, что
    захочется сделать, станет выключить повторы в коде.
    """

    async def instant(_seconds: float) -> None:
        return None

    async def no_waiting(_self: object) -> None:
        return None

    # Гасится имя в модуле повторов, а не `asyncio.sleep` целиком: второе
    # правит сам модуль asyncio и молча ускоряет любой другой сон в проекте.
    # Поймано тестом паузы обхода: он видел ноль вместо пятидесяти
    # миллисекунд и выглядел как дефект ограничителя.
    monkeypatch.setattr("backend.shared.net.retry._sleep", instant)
    # Ограничитель частоты гасится целиком, а не через сон: его окно
    # считается по часам, и «сон без сна» превращает ожидание
    # в холостой цикл на настоящую минуту. Поймано ровно так: набор
    # из двадцати тестов стал идти минуту.
    monkeypatch.setattr("backend.shared.net.retry.RateLimiter.acquire", no_waiting)


@pytest.fixture(autouse=True)
def _no_real_alerts(monkeypatch: pytest.MonkeyPatch) -> None:
    """Тесты не шлют настоящих тревог, даже если в `.env` разработчика лежит
    боевой токен бота: настройки читаются из `.env` рабочей копии, и прогон,
    остановленный тестом, иначе уходил бы в чат живым сообщением. Тесты
    тревог задают свой токен и свой транспорт (`tests/test_alerts.py`)."""
    monkeypatch.setattr("backend.config.alerts.TELEGRAM_BOT_TOKEN", "")
    monkeypatch.setattr("backend.config.alerts.TELEGRAM_CHAT_ID", "")


@pytest.fixture(autouse=True)
def _no_real_model(monkeypatch: pytest.MonkeyPatch) -> None:
    """Тесты не зовут настоящую модель, даже если в `.env` разработчика лежит ключ:
    в CI ключа нет, а на рабочей копии сборка писем в тесте консоли уходила
    к провайдеру модели (ревью 20.10.2026) — токены за чужой счёт и тексты наружу.
    Ключ читается в момент вызова (`llm_cfg.API_KEY`), поэтому пустого здесь хватает;
    тест, которому нужен ключ, ставит свой вместе с подставным транспортом."""
    monkeypatch.setattr("backend.config.llm.API_KEY", "")


@pytest.fixture(autouse=True)
def _model_answers_the_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    """Смета, запуск, «Продолжить» и пересуд спрашивают модель до первой траты
    (`shared/llm.probe`, 20.10.2026) — в тестах никогда настоящую: ключ пуст (`_no_real_model`),
    и проверка закрыла бы каждый запуск. Модель «ответила»; тесты проверки ставят настоящую
    функцию с подставным транспортом (`tests/test_model_no_credits.py`)."""

    async def answered(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr("backend.shared.llm.probe", answered)


@pytest.fixture(autouse=True)
def _no_real_kommo(monkeypatch: pytest.MonkeyPatch) -> None:
    """Тесты не пишут в настоящий Kommo, даже если в `.env` разработчика лежат
    живой режим и ключ: сделка в чужой CRM — побочный эффект, который не
    отзывается. Живой клиент тесты собирают сами, с подставным транспортом
    (`tests/test_sales_kommo.py`, шлюз — `tests/test_sales_kommo_gateway.py`)."""
    monkeypatch.setattr("backend.config.sales.KOMMO_PROVIDER", "fixture")
    monkeypatch.setattr("backend.config.sales.KOMMO_TOKEN", "")
    for name in ("KOMMO_GATEWAY_URL", "KOMMO_GATEWAY_KEY"):
        monkeypatch.setattr(f"backend.config.sales.{name}", "")


@pytest.fixture(autouse=True)
def _no_real_sales_bot(monkeypatch: pytest.MonkeyPatch) -> None:
    """Тесты не пишут телемаркетологу и в группу продаж, даже если в `.env`
    разработчика лежат живой бот и номера чатов: сообщение о лиде живому
    человеку не отзывается. Тесты бота задают свой токен и подставной
    транспорт (`tests/test_sales_telegram.py`)."""
    monkeypatch.setattr("backend.config.sales.TELEGRAM_BOT_TOKEN", "")
    monkeypatch.setattr("backend.config.sales.TELEGRAM_CHAT_ID", "")
    monkeypatch.setattr("backend.config.sales.TELEGRAM_GROUP_CHAT_ID", "")


@pytest.fixture(autouse=True)
def _no_real_autosend(monkeypatch: pytest.MonkeyPatch) -> None:
    """Тесты не включают автоотправку, автосборку и конвейер плана работ продаж, даже если они
    включены в `.env` разработчика: циклы процесса разбора (`workers/reaper.py`) тесты гоняют
    целиком, и проход слал бы письма, ставил сборки и прогоны сбора по базе из настроек. Тесты
    проходов включают их сами (`tests/test_sales_autosend.py`, `tests/test_sales_autobuild.py`,
    `tests/test_sales_plan_tick.py`)."""
    monkeypatch.setattr("backend.config.sales.AUTOSEND", False)
    monkeypatch.setattr("backend.config.sales.AUTOBUILD", False)
    monkeypatch.setattr("backend.config.sales_plan.ENABLED", False)


@pytest.fixture(autouse=True)
def _no_topic_model_unasked(monkeypatch: pytest.MonkeyPatch) -> None:
    """Тесты не зовут модель тематики сайта, даже если в `.env` разработчика лежит живой ключ:
    прогон в тестах подменяет судью, а тему определяет рядом с ним (`topics/step.py`), и без
    этой строки каждый тест прогона ходил бы к настоящей модели. Тесты тематики включают
    её сами и подменяют вызов (`tests/test_topic_*.py`)."""
    monkeypatch.setattr("backend.config.topics.MODE", TopicMode.OFF)


@pytest.fixture(autouse=True)
def _no_address_check_unasked(monkeypatch: pytest.MonkeyPatch) -> None:
    """Сборка писем в тестах не проверяет адреса у Hunter, пока тест сам этого не попросил:
    рубильник проверки перед первым письмом включён по умолчанию (`config/contacts.py`), и без
    этой строки каждая сборка в тестах шла бы к проверяльщику — в CI без ключа это отказ «ключ
    не задан» и ни одного письма, а с ключом из `.env` разработчика — платный вызов. Тесты
    проверки включают её сами и подставляют проверяльщика (`tests/test_address_check*.py`)."""
    monkeypatch.setattr("backend.config.contacts.VERIFY_BEFORE_LETTER", {})


@pytest.fixture(autouse=True)
def _no_sales_notice_in_a_real_queue(monkeypatch: pytest.MonkeyPatch) -> None:
    """Сообщение о черновике продаж из теста не встаёт в очередь из настроек: Redis
    по умолчанию — общий, и чужой воркер отправил бы его своим ботом по своей базе.
    Крючок шва видит «очередь недоступна» и пишет строку в журнал; тесты сообщения
    подставляют свою очередь (`tests/test_sales_draft_notify.py`)."""

    def refused() -> object:
        raise RedisError("тесты не ставят сообщения о черновиках продаж в настоящую очередь")

    monkeypatch.setattr("backend.features.sales.agent.notify.sales_queue", refused)


@pytest.fixture(autouse=True)
def _no_real_redis(monkeypatch: pytest.MonkeyPatch) -> None:
    """Набор не ходит в Redis из настроек: по умолчанию это общий Redis машины, и задача из
    теста без подставной очереди ушла бы чужому воркеру, а «есть ли воркеры» на экране
    прогонов зависело бы от того, что на машине запущено. Закрытый порт — отказ сразу;
    объекты очереди `rq` собираются без сети, как и были. Тесты очереди подставляют свою."""
    monkeypatch.setattr("backend.config.storage.REDIS_URL", "redis://127.0.0.1:1/0")


@pytest.fixture(autouse=True)
def _no_screen_caps_from_another_test() -> Iterator[None]:
    """Потолки модели с экрана «Расход» — память процесса (`core/llm_caps.py`): база теста
    откатывается, а память нет, и потолок, заданный одним тестом, держал бы следующий."""
    llm_caps.forget()
    yield
    llm_caps.forget()


@pytest.fixture(autouse=True)
def _no_providers_answer_from_another_test(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ответ провайдеров экрану сторожа живёт минуту в памяти процесса (`watchdog_routes.PROBES`):
    у каждого теста он свой, пустой. Иначе тест получил бы ответ, оставленный соседним, и его
    подмена `probe_providers` молча не сработала бы. Так же и правило тревоги провайдеров
    (`silence.WATCH`): молчание, начатое соседним тестом, не в счёт этого. И услышанный
    опросом ответ Ahrefs (`key_watch.HEARD`): чужой ответ лёг бы снимком ключа в этот тест.
    И услышанный ответ Hunter (`hunter_watch.HEARD`) — по той же причине.
    И остаток на счету выдачи (`funds_watch.SEEN`): чужой поднял бы тревогу «пополните счёт».
    И названный провайдером остаток (`funds.LAST`, минута в памяти): чужой заслонил бы счёт
    поддельного провайдера этого теста."""
    monkeypatch.setattr(watchdog_routes, "PROBES", watchdog_routes.Probes())
    monkeypatch.setattr(silence, "WATCH", silence.ProviderWatch())
    monkeypatch.setattr(key_watch, "HEARD", key_watch.Heard())
    monkeypatch.setattr(hunter_watch, "HEARD", hunter_watch.Heard())
    monkeypatch.setattr(funds_watch, "SEEN", funds_watch.Seen())
    monkeypatch.setattr(funds, "LAST", funds.Last())


@pytest.fixture(autouse=True)
def _recipient_dns_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    """Письмо с настоящим транспортом спрашивает DNS получателя (`letters/recipient_dns.py`): в
    сеть тест не ходит, домен отвечает, а молчание, начатое соседним тестом, не в счёт этого."""

    async def answers(_host: str, *, dns_timeout_sec: float | None = None) -> MailRoute:
        return MailRoute.MX

    monkeypatch.setattr(recipient_dns, "mail_route", answers)
    monkeypatch.setattr(recipient_dns, "MEMORY", recipient_dns.Memory())


@pytest.fixture(autouse=True)
def _no_real_serp_balance(monkeypatch: pytest.MonkeyPatch) -> None:
    """Смета и «Запустить» спрашивают остаток на счету выдачи (`serp/funds.provider_balance`,
    16.10.2026) — в тестах никогда у настоящего DataForSEO, даже если в `.env` разработчика
    лежат его ключи. Остаток неизвестен — проверки нет; тесты предохранителя ставят свой."""

    async def unknown(_ahrefs: object) -> None:
        return None

    monkeypatch.setattr("backend.features.serp.funds.provider_balance", unknown)


#: Имена петли: база, Redis и серверы самих тестов живут на ней.
_LOOPBACK_NAMES = frozenset({"", "localhost", "::1"})


def _loopback(host: object) -> bool:
    name = host.decode() if isinstance(host, bytes) else str(host or "")
    return name in _LOOPBACK_NAMES or name.startswith("127.") or name.endswith(".localhost")


@pytest.fixture(autouse=True)
def _no_real_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Тесты не ходят в настоящую сеть: имя не петли не распознаётся, соединение не с петлёй —
    отказ, как у машины без сети. Ревью 20.10.2026: тесты прогона и меню главных открывали
    `good.com`, `also-good.com` и `*.test` по-настоящему — в CI ответ чужого сайта решал, что
    увидит тест, а запрос уходил чужому серверу. Тест, которому нужен ответ сайта, ставит
    подставной транспорт или своё распознавание (`url_guard._resolved_addresses`)."""
    real_getaddrinfo = socket.getaddrinfo
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex

    def refuse(address: object) -> None:
        if isinstance(address, tuple) and address and not _loopback(address[0]):
            raise OSError(f"тест не ходит в сеть: соединение с {address!r}")

    def getaddrinfo(host: object, *args: Any, **kwargs: Any) -> Any:
        if not _loopback(host):
            raise socket.gaierror(socket.EAI_NONAME, f"тест не ходит в сеть: имя {host!r}")
        return real_getaddrinfo(host, *args, **kwargs)  # type: ignore[arg-type]

    def connect(self: socket.socket, address: Any) -> None:
        refuse(address)
        real_connect(self, address)

    def connect_ex(self: socket.socket, address: Any) -> int:
        refuse(address)
        return real_connect_ex(self, address)

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)


@pytest.fixture
def jwt_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    """Секрет подписи. Без него приложение не собирается — и это проверяется
    отдельным тестом, а не обходится умолчанием."""
    monkeypatch.setattr("backend.config.access.JWT_SECRET", "x" * 64)


@pytest.fixture
def api_app(session: AsyncSession, jwt_secret: None, monkeypatch: pytest.MonkeyPatch) -> FastAPI:
    # Свой счётчик попыток на каждый тест: общий на процесс копил бы
    # неудачи между тестами, и порядок запуска начал бы значить.
    monkeypatch.setattr(deps, "attempts", LoginAttempts(limit=5))

    app = create_app()
    app.dependency_overrides[deps.db_session] = lambda: session
    return app


@pytest.fixture
async def client(api_app: FastAPI) -> AsyncIterator[AsyncClient]:
    async with AsyncClient(
        transport=ASGITransport(app=api_app), base_url="http://test"
    ) as http_client:
        yield http_client


@pytest.fixture
def make_user(session: AsyncSession) -> Callable[..., Awaitable[UserModel]]:
    """Завести учётку прямо в базе, минуя маршруты: тесту нужен вошедший,
    а не проверка заведения."""

    async def _make(
        email: str,
        *,
        role: UserRole = UserRole.OPERATOR,
        password: str = "пароль-для-теста",
        is_active: bool = True,
        must_change_password: bool = False,
        permissions: dict[str, bool] | None = None,
    ) -> UserModel:
        repository = AccessRepository(session)
        user = await repository.create(email=email, password=password, role=role)
        await session.execute(
            update(UserModel)
            .where(UserModel.id == user.id)
            .values(
                is_active=is_active,
                must_change_password=must_change_password,
                permissions=permissions,
            )
        )
        await session.commit()
        await session.refresh(user)
        return user

    return _make


@pytest.fixture
def sign_in(client: AsyncClient) -> Callable[..., Awaitable[str]]:
    """Войти и получить пропуск тем же путём, каким его получает интерфейс."""

    async def _sign_in(email: str, password: str = "пароль-для-теста") -> str:
        response = await client.post("/api/auth/login", json={"email": email, "password": password})
        assert response.status_code == 200, response.text
        token = response.json()["token"]
        assert isinstance(token, str)
        return token

    return _sign_in


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


#: Заполненный юридический блок. Без него отправка отказывает — это
#: проверяется отдельным тестом.
FILLED = {
    "OUTREACH_SENDER_NAME": "Anna Ro",
    "OUTREACH_POSTAL_ADDRESS": "1 Main Street, Dublin",
    "OUTREACH_UNSUBSCRIBE_URL": "https://ours.test/stop",
    # Им подписана метка донора в ссылке отписки: без секрета ссылка
    # не собирается, и юридический блок остаётся незаполненным.
    "OUTREACH_INBOUND_SECRET": "unsubscribe-secret",
}


@pytest.fixture
def filled_legal(monkeypatch: pytest.MonkeyPatch) -> None:
    """Заполнить то, без чего письмо отправлять нельзя."""
    monkeypatch.setattr(outreach_cfg, "SENDER_NAME", FILLED["OUTREACH_SENDER_NAME"])
    monkeypatch.setattr(outreach_cfg, "POSTAL_ADDRESS", FILLED["OUTREACH_POSTAL_ADDRESS"])
    monkeypatch.setattr(outreach_cfg, "UNSUBSCRIBE_URL", FILLED["OUTREACH_UNSUBSCRIBE_URL"])
    monkeypatch.setattr(outreach_cfg, "INBOUND_SECRET", FILLED["OUTREACH_INBOUND_SECRET"])


@pytest.fixture(autouse=True)
def _no_second_judge_round(monkeypatch: pytest.MonkeyPatch) -> None:
    """Судья рекламодателей в тестах — без второго круга, что бы ни стояло в `.env` рабочей копии
    (`LLM_ADVERTISER_JUDGE_SECOND_MODEL`): иначе каждый подставной «не понять» спрашивал бы вторую
    модель. Тесты второго круга включают его сами (`tests/test_advertiser_judge_second.py`)."""
    monkeypatch.setattr("backend.config.llm.ADVERTISER_JUDGE_SECOND_MODEL", "")


async def make_donor(
    session: AsyncSession,
    host: str,
    *,
    email: str | None = None,
    dr: int = 30,
    review: str | None = "accepted",
) -> DomainModel:
    """Подходящий донор, при желании с адресом.

    По умолчанию — принятый человеком: контакты и письма получают только
    принятых, и «донор, готовый к работе» в тестах значит именно это.
    `review=None` — годный по порогам, но ещё не рассмотренный.
    """
    domain = DomainModel(host=host)
    session.add(domain)
    await session.flush()
    session.add(DonorModel(domain_id=domain.id, status=DonorStatus.SUITABLE, dr=dr, review=review))
    if email is not None:
        session.add(ContactModel(domain_id=domain.id, email=email, source=ContactSource.PAGE))
    await session.flush()
    return domain


async def make_sender(session: AsyncSession, email: str, *, cap: int = 20) -> SenderModel:
    """Ящик, которым можно писать сегодня."""
    sender = SenderModel(
        domain=email.split("@", 1)[1],
        email=email,
        stage=Stage.DONORS,
        daily_cap=cap,
        status=SenderStatus.FREE,
        enabled=True,
        warmup_started_at=None,
    )
    session.add(sender)
    await session.flush()
    return sender


@pytest.fixture(autouse=True)
def _no_watch_memory_in_a_real_redis(monkeypatch: pytest.MonkeyPatch) -> None:
    """Сказанное лентой тревог сторожа (`ops/alarm_feed.py`) из теста не читается из Redis
    из настроек и не пишется туда: Redis по умолчанию — общий, и reaper разработчика принял
    бы тревоги теста за свои и сказал бы о них «прошло» в свой чат. Лента видит «Redis
    недоступен» и помнит память процесса; тесты перезапуска подставляют свой Redis
    (`tests/test_mail_watch_seams.py`)."""

    def refused() -> object:
        raise RedisError("тесты не пишут сказанное сторожем в настоящий Redis")

    monkeypatch.setattr("backend.features.ops.alarm_feed.connection", refused)


#: Минута, которую называет лента тревог в тестах, — 03:11 по Москве (`alarm_feed.wall_clock`).
WATCH_MINUTE = datetime(2026, 11, 17, 0, 11, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _watch_words_at_a_fixed_minute(monkeypatch: pytest.MonkeyPatch) -> None:
    """Лента тревог называет время — «С 03:11 МСК.», «03:11–03:21 МСК, 10 минут»: в тестах её
    часы стоят на одной минуте, и текст не зависит от минуты прогона. Тесты, которым нужен ход
    времени, ставят свои часы."""
    monkeypatch.setattr("backend.features.ops.alarm_feed.wall_clock", lambda: WATCH_MINUTE)


class SessionStore:
    """Redis сеансов входа (`access/sessions.py`) в памяти теста: строки и их сроки (`ttl`);
    `down` — не отвечает ни на чтение, ни на запись; `writes` — сколько было записей."""

    def __init__(self) -> None:
        self.values: dict[str, bytes] = {}
        self.ttl: dict[str, int] = {}
        self.down = False
        self.writes = 0

    def mget(self, *keys: str) -> list[bytes | None]:
        self._answer()
        return [self.values.get(key) for key in keys]

    def set(self, key: str, value: str, *, ex: int) -> bool:
        self._answer()
        self.writes += 1
        self.values[key] = value.encode()
        self.ttl[key] = ex
        return True

    def _answer(self) -> None:
        if self.down:
            raise RedisConnectionError("выдуманный Redis сеансов не отвечает")


@pytest.fixture(autouse=True)
def session_store(monkeypatch: pytest.MonkeyPatch) -> SessionStore:
    """Сеансы входа (`access/sessions.py`) — в памяти теста, свои у каждого: Redis из настроек —
    общий Redis машины, а каждый запрос с пропуском читает и пишет метки сеанса. Тесты сеанса
    берут хранилище фикстурой: смотрят ключи и сроки, гасят его (`down`)."""
    store = SessionStore()
    monkeypatch.setattr(sessions, "connection", lambda: store)
    monkeypatch.setattr(sessions, "complaints", sessions.Complaints())
    return store


class MarkStore:
    """Redis следа модели (`shared/llm_marks.py`) в памяти теста: хэши и списки; `down` — не
    отвечает ни на чтение, ни на запись. Команды очереди (`pipeline`) применяются сразу."""

    def __init__(self) -> None:
        self.hashes: dict[str, dict[str, str]] = {}
        self.lists: dict[str, list[str]] = {}
        self.down = False

    def __enter__(self) -> MarkStore:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def pipeline(self) -> MarkStore:
        self._answer()
        return self

    def execute(self) -> list[object]:
        return []

    def hset(
        self,
        key: str,
        field: str | None = None,
        value: object = None,
        *,
        mapping: dict[str, object] | None = None,
    ) -> int:
        self._answer()
        found = self.hashes.setdefault(key, {})
        if field is not None:
            found[field] = str(value)
        found.update({name: str(one) for name, one in (mapping or {}).items()})
        return 1

    def hgetall(self, key: str) -> dict[bytes, bytes]:
        self._answer()
        return {name.encode(): one.encode() for name, one in self.hashes.get(key, {}).items()}

    def lpush(self, key: str, *values: str) -> int:
        self._answer()
        found = self.lists.setdefault(key, [])
        found[:0] = list(reversed(values))
        return len(found)

    def ltrim(self, key: str, start: int, end: int) -> bool:
        self.lists[key] = self.lists.get(key, [])[start : end + 1]
        return True

    def expire(self, _key: str, _seconds: int) -> bool:
        return True

    def lrange(self, key: str, start: int, end: int) -> list[bytes]:
        self._answer()
        found = self.lists.get(key, [])
        return [one.encode() for one in found[start : None if end == -1 else end + 1]]

    def _answer(self) -> None:
        if self.down:
            raise RedisConnectionError("выдуманный Redis следа модели не отвечает")


@pytest.fixture(autouse=True)
def model_marks(monkeypatch: pytest.MonkeyPatch) -> MarkStore:
    """След вызовов модели (`shared/llm_marks.py`) — в памяти теста, свой у каждого: его пишет
    каждый вызов модели, а Redis из настроек — общий Redis машины. Тесты сторожа модели берут
    хранилище фикстурой: смотрят след и гасят его (`down`). Строки о молчании Redis и прежний ответ
    сторожа (`model_watch.LAST`) — тоже свои: чужие спрятали бы строку и молчание этого теста."""
    store = MarkStore()
    monkeypatch.setattr(llm_marks, "connection", lambda: store)
    monkeypatch.setattr(llm_marks, "complaints", llm_marks.Complaints())
    monkeypatch.setattr(model_watch, "LAST", model_watch.Last())
    return store


@pytest.fixture(autouse=True)
def model_holds(monkeypatch: pytest.MonkeyPatch) -> HoldBook:
    """Резервы вызовов модели (`shared/llm_spend.py`) — в памяти теста, свои у каждого: ядро
    расхода подключает учёт при импорте, и пишет он своей сессией из настроек, а не в базу теста.
    Тест самого учёта (`test_model_holds.py`) зовёт ядро напрямую."""
    book = HoldBook()
    monkeypatch.setattr(llm_spend, "_ledger", [book])
    return book


@pytest.fixture(autouse=True)
def _no_model_row_outside_the_call(monkeypatch: pytest.MonkeyPatch) -> None:
    """Сторож двойного счёта (30.11.2026): место, которое пишет токены модели само
    (`usage.record` с операцией модели), — ошибка теста, а не строка журнала, как на проде."""
    monkeypatch.setattr(usage, "_outside_the_call", model_row_outside_the_call)


class LostBook:
    """Оценки потерянных платных вызовов данных (`core/usage_holds.estimate`) в памяти теста.
    Операция проверяется, как у ядра (`usage.record`): опечатка места вызова прошла бы тесты
    и упала бы на проде."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    async def __call__(
        self,
        *,
        operation: str,
        topic: str,
        units: int | None = None,
        amount_usd: float | None = None,
        stage: Stage | None = None,
    ) -> None:
        assert operation in usage.OPERATION_PROVIDERS, operation
        self.rows.append(
            {"operation": operation, "units": units, "amount_usd": amount_usd, "stage": stage}
        )


@pytest.fixture(autouse=True)
def lost_estimates(monkeypatch: pytest.MonkeyPatch) -> LostBook:
    """Оценки потерянных платных вызовов — в памяти теста: ядро пишет их своей сессией из
    настроек и своей фиксацией, мимо отката теста. Тест самого ядра зовёт его напрямую."""
    book = LostBook()
    monkeypatch.setattr(usage_holds, "estimate", book)
    return book
