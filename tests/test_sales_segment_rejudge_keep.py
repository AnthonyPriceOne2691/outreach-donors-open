"""Ключи пересуда в отчёте прогона переживают запись прохода — на настоящей базе, двумя сессиями.

Проход прогона грузит прогон один раз и пишет отчёт целиком из памяти, а блок пересуда (`rejudge`)
и сумму пересудов (`rejudges`) пишут другие транзакции правкой своего ключа: маршрут запуска —
«поставлен», задача пересуда, которой отказал замок прогона, — «остановлен». Стенд 10.12: блок
«остановлен» пропал с коммитом прохода. Сессия прохода берёт ключи пересуда из базы под замком
строки (`segment_rejudge_report.keep_block`):

- блок и сумма, записанные после того, как проход загрузил прогон, остаются, и запись прохода
  ложится рядом;
- «остановлен» задачи, которой отказал замок прохода, не становится снова «поставлен»;
- правка пересуда, которую запись прохода ждала на замке строки, не теряется — и у конца повтора
  после сбоя: ключи читаются под тем же замком, что и пишутся;
- замок — тот же, что у UPDATE прогона: проверка внешнего ключа у вставки строки со ссылкой на
  прогон записи прохода не ждёт;
- ключа нет в базе — нет его и в записи прохода.

Проход — настоящая задача (`segment_jobs.run_once`: замок прогона, своя сессия, клиенты, пульс),
его тело — подделка: грузит прогон и пишет отчёт, как `segment_run`. Так тесты видят и то, что
слушатель висит на сессиях прохода и повтора. Данные выдуманы.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import pytest
from backend.config import sales as sales_cfg
from backend.config import storage
from backend.features.sales import run_lock, segment_jobs, segment_rejudge
from backend.features.sales.segment_models import SalesSegmentRunModel
from backend.features.sales.segment_progress import AGAIN_KEY
from backend.features.sales.segment_rejudge_report import (
    DONE,
    KEY,
    QUEUED,
    STOPPED,
    TOTALS,
    add_totals,
    block_of,
    totals_of,
    write_block,
)
from backend.features.sales.segment_run import Again
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from tests.committed_db import committed_sessions
from tests.conftest import TEST_DSN
from tests.test_sales_segment_run import hypothesis

Run = SalesSegmentRunModel
Factory = async_sessionmaker[AsyncSession]

#: Ход прохода, который пишет подделка, — как `segment_progress.enter`.
PROGRESS = {"stage": "judge", "done": 3, "total": 9}
#: Блок пересуда, который пишет другая транзакция, пока проход идёт.
BLOCK = {"state": STOPPED, "error": "пересуд не выполнен: проверка", "sites": {}}
#: Сколько соединений ждут замка, который держит соединение `pid`.
WAITERS = text("SELECT count(*) FROM pg_stat_activity WHERE :pid = ANY(pg_blocking_pids(pid))")


@pytest.fixture(autouse=True)
def _job(monkeypatch: pytest.MonkeyPatch) -> None:
    """Задачи ходят в тестовую базу, продажи включены, выдача и проверка адресов — настроены."""
    monkeypatch.setattr(storage, "DSN", TEST_DSN)
    monkeypatch.setattr(sales_cfg, "ENABLED", True)
    monkeypatch.setattr(sales_cfg, "VERIFIER_PROVIDER", "fixture")
    monkeypatch.setattr("backend.config.serp.PROVIDER", "dataforseo")
    monkeypatch.setattr("backend.config.serp.LOGIN", "login-test")
    monkeypatch.setattr("backend.config.serp.PASSWORD", "password-test")  # pragma: allowlist secret


@pytest.fixture
async def factory() -> AsyncIterator[Factory]:
    async with committed_sessions() as made:
        yield made


async def _seeded(factory: Factory, report: dict[str, Any]) -> int:
    """Прогон с отчётом `report` — закоммичен: его видят все сессии."""
    async with factory() as session:
        owner = await hypothesis(session)
        run = Run(
            hypothesis_id=owner.id,
            keywords=["купить горный велосипед"],
            country="us",
            language="en",
            depth_pages=1,
            mode="enforce",
            estimate={},
            report=report,
        )
        session.add(run)
        await session.commit()
        return run.id


async def _report_of(factory: Factory, run_id: int) -> dict[str, Any]:
    """Отчёт прогона, как он лежит в базе."""
    async with factory() as session:
        return dict(await session.scalar(select(Run.report).where(Run.id == run_id)) or {})


async def _waited_on(factory: Factory, pid: int) -> None:
    """Дождаться, пока чужое соединение встанет ждать замка соединения `pid`, — не дольше 5 с.
    Каждая проверка — своей транзакцией: список соединений база отдаёт снимком на транзакцию."""
    async with factory() as watcher:
        for _ in range(500):
            waiting = await watcher.scalar(WAITERS, {"pid": pid})
            await watcher.rollback()
            if waiting:
                return
            await asyncio.sleep(0.01)
    pytest.fail("запись прохода не встала ждать замка строки, который держит пересуд")


async def _write_while_waited_on(factory: Factory, run_id: int, held: asyncio.Event) -> None:
    """Пересуд пишет блок (`BLOCK`) и держит замок строки без коммита (`held`), пока чужая запись
    не встанет его ждать, — затем коммит."""
    async with factory() as rejudge:
        await write_block(rejudge, run_id, BLOCK)
        pid = await rejudge.scalar(select(func.pg_backend_pid()))
        held.set()
        await _waited_on(factory, pid)
        await rejudge.commit()


async def test_the_block_and_totals_written_after_the_pass_loaded_the_run_stay(
    factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Пересуд записал блок и сумму, когда проход уже загрузил прогон: запись прохода — с ними, и
    память прохода после записи — та же, что в базе."""
    earlier = {"judge": {"tokens": 1234}, TOTALS: {"count": 1, "tokens": 500}}
    seeded = await _seeded(factory, earlier)

    async def execute(session: AsyncSession, run_id: int, _deps: object) -> dict[str, Any]:
        run = await session.get(Run, run_id)  # проход грузит прогон один раз
        assert run is not None
        async with factory() as rejudge:  # пересуд пишет свои ключи своей транзакцией
            await write_block(rejudge, run_id, BLOCK)
            await add_totals(rejudge, run_id, spent={"tokens": 77}, started=True)
            await rejudge.commit()
        run.report = {**run.report, "progress": PROGRESS}
        await session.commit()
        return dict(run.report)

    monkeypatch.setattr(segment_jobs, "execute", execute)

    found = await segment_jobs.run_once(seeded)

    stored = await _report_of(factory, seeded)
    assert block_of(stored) == BLOCK
    assert totals_of(stored) == totals_of({TOTALS: {"count": 2, "tokens": 577}})
    assert (stored["progress"], stored["judge"]) == (PROGRESS, {"tokens": 1234})
    assert (block_of(found), totals_of(found)) == (BLOCK, totals_of(stored))


async def test_a_rejudge_refused_by_the_pass_lock_stays_stopped_not_queued(
    factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Маршрут поставил пересуд, повтор прогона загрузил «поставлен», а задача пересуда упёрлась в
    замок повтора и записала «остановлен»: запись повтора не возвращает «поставлен» — с ним экран
    показывал бы «поставлен» навсегда. Уже после flush, до коммита, запись повтора несёт
    «остановлен», и память повтора — тоже."""
    seeded = await _seeded(factory, {KEY: {"state": QUEUED}})
    states: list[str] = []

    async def again(
        session: AsyncSession, run_id: int, _verifier: object, what: Again
    ) -> dict[str, Any]:
        run = await session.get(Run, run_id)
        assert run is not None
        states.append(block_of(run.report)["state"])
        with pytest.raises(run_lock.RunBusyError, match=segment_rejudge.RUN_HOLDS):
            await segment_rejudge.run_once(run_id)  # замок прогона держит этот повтор
        run.report = {**run.report, AGAIN_KEY: {"what": what.value, "done": 0}}
        await session.flush()
        written = await session.scalar(select(Run.report[KEY]).where(Run.id == run_id))
        states.extend([written["state"], block_of(run.report)["state"]])
        await session.commit()
        return dict(run.report)

    monkeypatch.setattr(segment_jobs, "again", again)

    await segment_jobs.run_once(seeded, Again.DUE)

    stored = await _report_of(factory, seeded)
    assert states == [QUEUED, STOPPED, STOPPED]
    assert block_of(stored)["state"] == STOPPED
    assert segment_rejudge.RUN_HOLDS in block_of(stored)["error"]
    assert stored[AGAIN_KEY] == {"what": Again.DUE.value, "done": 0}


async def test_a_rejudge_write_the_pass_waited_for_on_the_row_lock_is_not_lost(
    factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Пересуд записал блок и не закоммитил, когда проход начал запись: проход ждёт замок строки
    уже на чтении ключей пересуда и после коммита пересуда читает его блок. Читай он без замка —
    прочёл бы прежний отчёт, дождался бы замка на UPDATE и затёр бы блок."""
    seeded = await _seeded(factory, {})

    async def execute(session: AsyncSession, run_id: int, _deps: object) -> dict[str, Any]:
        run = await session.get(Run, run_id)
        assert run is not None
        run.report = {**run.report, "progress": PROGRESS}
        held = asyncio.Event()
        rejudge = asyncio.create_task(_write_while_waited_on(factory, run_id, held))
        await held.wait()  # блок записан, замок строки — у пересуда, коммита ещё нет
        await session.commit()
        await rejudge
        return dict(run.report)

    monkeypatch.setattr(segment_jobs, "execute", execute)

    await segment_jobs.run_once(seeded)

    stored = await _report_of(factory, seeded)
    assert (block_of(stored), stored["progress"]) == (BLOCK, PROGRESS)


async def test_the_end_of_a_failed_again_keeps_the_rejudge_block(
    factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Повтор упал: конец повтора снимает его ход своей сессией, когда замок прогона уже снят, и
    пересуд в это время может писать свой блок — запись конца повтора его не затирает."""
    seeded = await _seeded(factory, {AGAIN_KEY: {"what": Again.DUE.value, "done": 0}})
    rejudges: list[asyncio.Task[None]] = []

    async def again(
        _session: AsyncSession, run_id: int, _verifier: object, _what: Again
    ) -> dict[str, Any]:
        held = asyncio.Event()
        rejudges.append(asyncio.create_task(_write_while_waited_on(factory, run_id, held)))
        await held.wait()
        raise RuntimeError("повтор упал")

    monkeypatch.setattr(segment_jobs, "again", again)

    with pytest.raises(RuntimeError, match=r"^повтор упал$"):
        await segment_jobs.run_once(seeded, Again.DUE)
    await asyncio.gather(*rejudges)

    stored = await _report_of(factory, seeded)
    assert (block_of(stored), AGAIN_KEY in stored) == (BLOCK, False)


async def test_the_pass_write_does_not_hold_up_rows_that_refer_to_the_run(
    factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ключи читаются под `FOR NO KEY UPDATE` — тем же замком, что берёт UPDATE прогона, — а не под
    `FOR UPDATE`: проверка внешнего ключа у вставки строки со ссылкой на прогон (кандидат, ключ
    плана; `FOR KEY SHARE`) записи прохода не ждёт — как не ждала и без чтения ключей."""
    seeded = await _seeded(factory, {})
    shared: list[int | None] = []

    async def execute(session: AsyncSession, run_id: int, _deps: object) -> dict[str, Any]:
        run = await session.get(Run, run_id)
        assert run is not None
        run.report = {**run.report, "progress": PROGRESS}
        await session.flush()  # замок строки — у прохода до коммита
        lock = select(Run.id).where(Run.id == run_id)
        async with factory() as other:  # как проверка внешнего ключа — только без ожидания
            shared.append(
                await other.scalar(lock.with_for_update(read=True, key_share=True, nowait=True))
            )
        await session.commit()
        return dict(run.report)

    monkeypatch.setattr(segment_jobs, "execute", execute)

    await segment_jobs.run_once(seeded)

    assert shared == [seeded]


async def test_a_rejudge_key_gone_from_the_base_is_not_written_back(
    factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ключи пересуда в записи прохода — ровно как в базе: ключа там нет — нет и в записи, даже
    если проход загрузил его раньше."""
    seeded = await _seeded(factory, {KEY: {"state": DONE, "sites": {}}, TOTALS: {"count": 1}})

    async def execute(session: AsyncSession, run_id: int, _deps: object) -> dict[str, Any]:
        run = await session.get(Run, run_id)
        assert run is not None
        async with factory() as other:
            gone = await other.get(Run, run_id)
            assert gone is not None
            gone.report = {TOTALS: gone.report[TOTALS]}
            await other.commit()
        run.report = {**run.report, "progress": PROGRESS}
        await session.commit()
        return dict(run.report)

    monkeypatch.setattr(segment_jobs, "execute", execute)

    await segment_jobs.run_once(seeded)

    assert await _report_of(factory, seeded) == {TOTALS: {"count": 1}, "progress": PROGRESS}
