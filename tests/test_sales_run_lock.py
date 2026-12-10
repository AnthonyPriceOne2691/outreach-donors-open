"""Замок прогона (`run_lock`): проход прогона и его пересуд не идут разом — на настоящей базе.

Две копии воркера долгих задач продаж: проверка «идёт ли другая задача» у постановки — не атомарна,
и обе задачи одного прогона могут встать в очередь. Замок берёт сама задача в начале:

- вторая задача того же прогона кончается словами сразу и не ждёт; другой прогон — свой замок;
- соединение замка не стоит с открытой транзакцией, пока задача идёт;
- конец задачи снимает замок — его видит чужое соединение;
- проход прогона, чей замок держит пересуд, не идёт, а пересуд, чей замок держит проход, не
  выполнен; после конца другой задачи — идут;
- классы двухключевых замков кода не совпадают и укладываются в int4: совпади класс прогона с
  классом домена — прогон №N и домен №N держали бы друг друга молча.
"""

from __future__ import annotations

import ast
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from backend.config import sales as sales_cfg
from backend.config import storage
from backend.features.sales import run_lock, segment_jobs, segment_rejudge
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine
from tests.conftest import TEST_DSN


@pytest.fixture
async def engine() -> AsyncIterator[AsyncEngine]:
    """Движок задачи — свой пул соединений, как у задачи очереди."""
    made = create_async_engine(TEST_DSN)
    yield made
    await made.dispose()


@pytest.fixture(autouse=True)
def _job(monkeypatch: pytest.MonkeyPatch) -> None:
    """Задачи ходят в тестовую базу, продажи включены, выдача и проверка адресов — настроены."""
    monkeypatch.setattr(storage, "DSN", TEST_DSN)
    monkeypatch.setattr(sales_cfg, "ENABLED", True)
    monkeypatch.setattr(sales_cfg, "VERIFIER_PROVIDER", "fixture")
    monkeypatch.setattr("backend.config.serp.PROVIDER", "dataforseo")
    monkeypatch.setattr("backend.config.serp.LOGIN", "login-test")
    monkeypatch.setattr("backend.config.serp.PASSWORD", "password-test")  # pragma: allowlist secret


async def _free(run_id: int) -> bool:
    """Свободен ли замок прогона — с соединения чужого пула: взять и сразу отпустить."""
    other = create_async_engine(TEST_DSN)
    try:
        async with other.connect() as conn:
            lock = run_lock.RUN_LOCK
            taken = bool(await conn.scalar(select(func.pg_try_advisory_lock(lock, run_id))))
            if taken:
                await conn.scalar(select(func.pg_advisory_unlock(lock, run_id)))
            return taken
    finally:
        await other.dispose()


async def test_one_job_holds_the_run_and_another_of_it_ends_at_once(engine: AsyncEngine) -> None:
    async with run_lock.held(engine, 41, "занято"):
        with pytest.raises(run_lock.RunBusyError, match=r"^занято$"):
            async with run_lock.held(engine, 41, "занято"):
                pytest.fail("второй замок того же прогона взялся")
        assert await _free(42)  # другой прогон — свой замок
        assert not await _free(41)
    assert await _free(41)  # конец задачи снимает замок


async def test_a_job_that_fails_lets_the_next_take_the_run_at_once(engine: AsyncEngine) -> None:
    """Задача упала — соединение замка закрывается в `finally`, а не уходит в пул с замком."""
    with pytest.raises(RuntimeError, match=r"^упала$"):
        async with run_lock.held(engine, 46, "занято"):
            raise RuntimeError("упала")
    assert await _free(46)
    async with run_lock.held(engine, 46, "занято"):  # следующая берёт замок сразу
        assert not await _free(46)


async def test_the_lock_connection_does_not_sit_in_an_open_transaction(engine: AsyncEngine) -> None:
    """База может обрывать соединения, стоящие в открытой транзакции, — замок бы с ними ушёл."""
    async with run_lock.held(engine, 43, "занято"), engine.connect() as conn:
        states = (
            await conn.execute(
                text(
                    "SELECT a.state FROM pg_locks l JOIN pg_stat_activity a ON a.pid = l.pid "
                    "WHERE l.locktype = 'advisory' AND l.classid::bigint = :lock "
                    "AND l.objid::bigint = :run AND l.objsubid = 2"
                ),
                {"lock": run_lock.RUN_LOCK, "run": 43},
            )
        ).scalars()
        assert list(states) == ["idle"]


async def test_a_pass_of_a_run_its_rejudge_holds_does_not_go(
    engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    went: list[int] = []

    async def execute(_session: AsyncSession, run_id: int, _deps: object) -> dict[str, Any]:
        went.append(run_id)
        return {}

    monkeypatch.setattr(segment_jobs, "execute", execute)
    async with run_lock.held(engine, 44, segment_rejudge.RUN_HOLDS):
        with pytest.raises(run_lock.RunBusyError, match=segment_jobs.REJUDGE_HOLDS):
            await segment_jobs.run_once(44)
    assert went == []
    assert await segment_jobs.run_once(44) == {}
    assert went == [44]


async def test_a_rejudge_of_a_run_its_pass_holds_is_not_done(
    engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    judged: list[int] = []

    async def rejudge(_session: AsyncSession, run_id: int, _deps: object) -> dict[str, Any]:
        judged.append(run_id)
        return {}

    monkeypatch.setattr(segment_rejudge, "rejudge", rejudge)
    async with run_lock.held(engine, 45, segment_jobs.REJUDGE_HOLDS):
        with pytest.raises(run_lock.RunBusyError, match=segment_rejudge.RUN_HOLDS):
            await segment_rejudge.run_once(45)
    assert judged == []
    assert await segment_rejudge.run_once(45) == {}
    assert judged == [45]


BACKEND = Path(__file__).resolve().parents[1] / "backend"
INT4 = range(-(2**31), 2**31)


def _two_key_classes() -> dict[str, int]:
    """Классы двухключевых замков кода: первый ключ каждого вызова `pg_*advisory*lock(a, b)` —
    имя константы модуля (своего или импортированного), её значение. Имя без числа — ошибка теста:
    класс замка должен читаться из кода, а не считаться на ходу."""
    found: dict[str, list[int]] = {}
    calls: list[tuple[str, str]] = []
    for path in sorted(BACKEND.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in tree.body:
            if (
                isinstance(node, ast.Assign)
                and isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, int)
            ):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        found.setdefault(target.id, []).append(node.value.value)
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
                continue
            if "advisory" in node.func.attr and "lock" in node.func.attr and len(node.args) == 2:
                first = node.args[0]
                name = first.id if isinstance(first, ast.Name) else getattr(first, "attr", None)
                assert name is not None, f"{path.name}: класс замка — не имя константы"
                calls.append((path.name, name))
    classes: dict[str, int] = {}
    for where, name in calls:
        values = set(found.get(name, []))
        assert len(values) == 1, f"{where}: класс {name} — {sorted(values) or 'нет числа'}"
        classes[name] = values.pop()
    return classes


def test_the_two_key_lock_classes_of_the_code_differ_and_fit_int4() -> None:
    classes = _two_key_classes()

    assert {"RUN_LOCK", "DOMAIN_LOCK", "CANDIDATES_LOCK"} <= set(classes)
    assert len(set(classes.values())) == len(classes), classes
    assert all(value in INT4 for value in classes.values()), classes
