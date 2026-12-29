"""Процесс разбора мёртвых: один проход — прогоны Этапа 1 и обходы Этапа 2.

Правила разбора проверены в своих файлах (`test_run_lifecycle.py`,
`test_crawl_lifecycle.py`); здесь — проводка процесса: своя база, очередь
и то, что отказ очереди не роняет проход. Очередь подменена.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import nullcontext
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock, Mock, call

import dns.asyncresolver
import dns.resolver
import pytest
from backend.config import storage
from backend.features.core.domain import CrawlStatus
from backend.features.core.models.crawl import CrawlRunModel
from backend.features.crawl.repository import queue_crawl
from backend.features.ops import silence
from backend.features.outreach import domain_day, domain_set
from backend.features.outreach.repository import EVERY_STAGE
from backend.workers import domain_dbl, reaper
from backend.workers.ticker import Pass
from sqlalchemy import text
from tests.conftest import TEST_DSN
from tests.test_domain_day import BEFORE, MIDNIGHT, _Board, _Redis
from tests.test_domain_set import _domain, _sender
from tests.test_send_race import committed_sessions


@pytest.fixture(autouse=True)
def _base(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(storage, "DSN", TEST_DSN)


async def test_sweep_resumes_a_dead_crawl(monkeypatch: pytest.MonkeyPatch) -> None:
    resumed: list[int] = []
    monkeypatch.setattr(reaper, "job_alive", lambda _job: False)
    monkeypatch.setattr(reaper, "job_failure", lambda _job: None)
    monkeypatch.setattr(
        reaper, "enqueue_crawl", lambda run_id: resumed.append(run_id) or f"next-{run_id}"
    )

    async with committed_sessions() as factory:
        async with factory() as session:
            run = await queue_crawl(session, "dead.example.test", by=None)
            run.status, run.job_id = CrawlStatus.RUNNING, "gone"
            await session.commit()
            await session.execute(
                text("UPDATE crawl_runs SET updated_at = now() - interval '10 minutes'")
            )
            await session.commit()

        await reaper.sweep()

        async with factory() as session:
            after = await session.get(CrawlRunModel, run.id)
    assert resumed == [run.id]
    assert after is not None
    assert (after.status, after.job_id, after.resumes) == (
        CrawlStatus.QUEUED,
        f"next-{run.id}",
        1,
    )


def test_silent_queue_is_not_a_crash(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_: Any, **__: Any) -> str:
        raise ConnectionError("Redis недоступен")

    class _Queue:
        enqueue = staticmethod(refuse)

    monkeypatch.setattr(reaper, "enqueue_crawl", refuse)
    monkeypatch.setattr(reaper, "runs_queue", _Queue)

    assert reaper._enqueue_crawl(5) is None
    assert reaper._enqueue(5) is None


async def test_watch_reports_silence_and_tells_the_feed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Тревоги базы — одной сессией и всех этапов (тревоги идут владельцу, а не на экран
    учётки), к ним — опрос провайдеров, итог — ленте тревог. Что сеть идёт после закрытия
    сессии — `tests/test_mail_watch_seams.py`."""
    seen: list[object] = []
    told: list[object] = []

    async def alarms(session: object, *, stages: object) -> list[str]:
        seen.append((session, stages))
        return ["тревога базы"]

    async def with_providers(found: list[str], **_: object) -> list[str]:
        return ["провайдер молчит", *found]

    async def tell(found: object, **_: object) -> None:
        told.append(found)

    monkeypatch.setattr(silence, "alarms", alarms)
    monkeypatch.setattr(silence, "with_providers", with_providers)
    monkeypatch.setattr(reaper.FEED, "tell", tell)

    async with committed_sessions():
        await reaper.watch()

    assert (len(seen), told) == (1, [["провайдер молчит", "тревога базы"]])
    assert seen[0][1] == EVERY_STAGE


def test_main_runs_all_loops(monkeypatch: pytest.MonkeyPatch) -> None:
    started: list[str] = []
    domains: list[tuple[float, Pass]] = []

    async def every(interval: float, work: Pass, *, name: str) -> None:
        started.append(name)
        if name == "Проверка доменов рассылки":
            domains.append((interval, work))

    monkeypatch.setattr(reaper, "every", every)
    monkeypatch.setattr(reaper, "check_storage", lambda: None)

    reaper.main()

    assert domains == [(600.0, domain_dbl.check_domains)]
    assert started == [
        "Разбор мёртвых прогонов",
        "Сторож тишины",
        "Сторож входов и прав",
        "Очередь загрузки обхода",
        "Повтор передачи лидов продаж",
        "Автоотправка писем продаж",
        "Автосборка очереди продаж",
        "Конвейер плана работ",
        "Очередь писем уходит сама",
        "Вид ответа рекламодателя",
        "Письма лиду без человека",
        "Проверка доменов рассылки",
    ]


async def test_loops_without_domain_handler_skip_dns_and_redis(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Без обработчика доменов остальные циклы запускаются самостоятельно."""
    started: list[str] = []
    redis = Mock(side_effect=AssertionError("Неожиданное обращение к Redis"))
    resolve = AsyncMock(side_effect=AssertionError("Неожиданное обращение к DNS"))

    async def every(_interval: float, work: Pass, *, name: str) -> None:
        started.append(name)
        if name == "Проверка доменов рассылки" or work is domain_dbl.check_domains:
            await work()

    monkeypatch.setattr(reaper, "every", every)
    monkeypatch.setattr(domain_dbl, "connection", redis)
    monkeypatch.setattr(dns.asyncresolver, "resolve", resolve)
    await reaper._loops()

    assert "Разбор мёртвых прогонов" in started
    assert "Сторож тишины" in started
    assert "Проверка доменов рассылки" not in started
    redis.assert_not_called()
    resolve.assert_not_called()


async def test_loops_schedule_the_supplied_domain_handler(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    handler = AsyncMock()
    scheduled: list[tuple[float, Pass]] = []

    async def every(interval: float, work: Pass, *, name: str) -> None:
        if name == "Проверка доменов рассылки":
            scheduled.append((interval, work))

    monkeypatch.setattr(reaper, "every", every)
    await reaper._loops(check_domains=handler)
    assert scheduled == [(600.0, handler)]
    handler.assert_not_called()


async def test_scheduled_domains_refresh_once_per_moscow_day(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Два запуска до полуночи дают один проход, после неё читаются оба источника заново."""
    scheduled: list[Pass] = []

    async def every(interval: float, work: Pass, *, name: str) -> None:
        if name == "Проверка доменов рассылки":
            assert interval == reaper.DOMAIN_POLL_SEC
            assert 0 < interval < 86400
            scheduled.append(work)

    board = _Board()
    clock = Mock()
    clock.now.side_effect = [BEFORE - timedelta(hours=1), BEFORE, MIDNIGHT]
    resolve = AsyncMock(
        side_effect=[dns.resolver.NXDOMAIN(), ["127.0.1.2"], dns.resolver.NXDOMAIN()],
    )
    monkeypatch.setattr(reaper, "every", every)
    monkeypatch.setattr(domain_dbl, "datetime", clock)
    monkeypatch.setattr(domain_dbl, "connection", lambda: nullcontext(_Redis(board)))
    monkeypatch.setattr(dns.asyncresolver, "resolve", resolve)
    await reaper._loops(check_domains=domain_dbl.check_domains)
    [tick] = scheduled
    assert tick is domain_dbl.check_domains
    first = call("mail.example.dbl.spamhaus.org.", "A", lifetime=5.0)
    added = call("new.example.dbl.spamhaus.org.", "A", lifetime=5.0)

    async with committed_sessions() as factory:
        async with factory() as session:
            session.add(_sender(1, "MAIL.example."))
            await session.commit()
        await tick()
        assert resolve.await_args_list == [first]
        async with factory() as session:
            session.add(_domain("new.example", paused=True))
            await session.commit()
        await tick()
        assert resolve.await_args_list == [first]
        await tick()
        assert resolve.await_args_list == [first, first, added]

    reports = [
        domain_day.Report.model_validate_json(value)
        for key, value in board.data.items()
        if ":result:" in key
    ]
    assert [(r.day, r.state, r.domains, r.listed) for r in reports] == [
        (domain_day.moscow_day(BEFORE), "done", ("mail.example",), ()),
        (
            domain_day.moscow_day(MIDNIGHT),
            "done",
            ("mail.example", "new.example"),
            ("mail.example",),
        ),
    ]


def _domain_worker(monkeypatch: pytest.MonkeyPatch, board: _Board, resolve: AsyncMock) -> Mock:
    clock = Mock()
    clock.now.return_value = BEFORE
    monkeypatch.setattr(domain_dbl, "datetime", clock)
    monkeypatch.setattr(domain_dbl, "connection", lambda: nullcontext(_Redis(board)))
    monkeypatch.setattr(dns.asyncresolver, "resolve", resolve)
    return clock


async def test_domain_restart_keeps_the_completed_moscow_day(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    board = _Board()
    resolve = AsyncMock(side_effect=dns.resolver.NXDOMAIN())
    clock = _domain_worker(monkeypatch, board, resolve)
    clock.now.return_value = BEFORE - timedelta(hours=1)
    async with committed_sessions() as factory:
        async with factory() as session:
            session.add(_sender(1, "restart.example"))
            await session.commit()
        await domain_dbl.check_domains()
        resolve.assert_awaited_once_with("restart.example.dbl.spamhaus.org.", "A", lifetime=5.0)
        restarted = AsyncMock(side_effect=AssertionError("Повторный запрос в те же сутки"))
        _domain_worker(monkeypatch, board, restarted)
        await domain_dbl.check_domains()
        restarted.assert_not_awaited()

    [report] = [
        domain_day.Report.model_validate_json(value)
        for key, value in board.data.items()
        if ":result:" in key
    ]
    assert (report.day, report.state, report.listed) == (domain_day.moscow_day(BEFORE), "done", ())


async def test_interrupted_domain_check_waits_for_next_moscow_day(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    board = _Board()
    interrupted = AsyncMock(side_effect=asyncio.CancelledError())
    clock = _domain_worker(monkeypatch, board, interrupted)
    clock.now.return_value = BEFORE - timedelta(hours=1)
    async with committed_sessions() as factory:
        async with factory() as session:
            session.add(_sender(1, "interrupted.example"))
            await session.commit()
        with pytest.raises(asyncio.CancelledError):
            await domain_dbl.check_domains()
        interrupted.assert_awaited_once()
        assert board.data

        resolve = AsyncMock(side_effect=dns.resolver.NXDOMAIN())
        restarted = _domain_worker(monkeypatch, board, resolve)
        caplog.clear()
        with caplog.at_level(logging.INFO, logger=domain_dbl.__name__):
            await domain_dbl.check_domains()
        resolve.assert_not_awaited()
        assert "не проверено" in caplog.text
        assert "в DBL" not in caplog.text

        restarted.now.return_value = MIDNIGHT
        await domain_dbl.check_domains()
        resolve.assert_awaited_once_with("interrupted.example.dbl.spamhaus.org.", "A", lifetime=5.0)

    reports = [
        domain_day.Report.model_validate_json(value)
        for key, value in board.data.items()
        if ":result:" in key
    ]
    [today] = [report for report in reports if report.day == domain_day.moscow_day(MIDNIGHT)]
    assert (today.state, today.domains, today.listed) == ("done", ("interrupted.example",), ())


async def test_domain_timeout_reports_unchecked_without_a_listing(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    board = _Board()
    resolve = AsyncMock(side_effect=dns.resolver.LifetimeTimeout())
    _domain_worker(monkeypatch, board, resolve)
    async with committed_sessions() as factory:
        async with factory() as session:
            session.add(_sender(1, "timeout.example"))
            await session.commit()
        with caplog.at_level(logging.INFO, logger=domain_dbl.__name__):
            await domain_dbl.check_domains()
            assert board.data
            assert "не проверено" in caplog.text
            assert "DNS не ответил" in caplog.text
            assert "в DBL" not in caplog.text
            caplog.clear()
            await domain_dbl.check_domains()

    resolve.assert_awaited_once_with("timeout.example.dbl.spamhaus.org.", "A", lifetime=5.0)
    [report] = [
        domain_day.Report.model_validate_json(value)
        for key, value in board.data.items()
        if ":result:" in key
    ]
    assert report.day == domain_day.moscow_day(BEFORE)
    assert report.state != "done"
    assert report.listed is None
    assert "не проверено" in caplog.text
    assert "в DBL" not in caplog.text


async def test_domain_sources_share_one_cyrillic_and_punycode_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    board = _Board()
    resolve = AsyncMock(side_effect=dns.resolver.NXDOMAIN())
    _domain_worker(monkeypatch, board, resolve)
    host = "xn--e1afmkfd.example"
    async with committed_sessions() as factory:
        async with factory() as session:
            session.add(_sender(1, "ПРИМЕР.example."))
            session.add(_domain(host, paused=True))
            await session.commit()
            assert await domain_set.collect(session) == [host]
        await domain_dbl.check_domains()
    resolve.assert_awaited_once_with(f"{host}.dbl.spamhaus.org.", "A", lifetime=5.0)


async def test_domain_dns_error_is_not_a_listing(monkeypatch: pytest.MonkeyPatch) -> None:
    resolve = AsyncMock(return_value=["127.255.255.254"])
    monkeypatch.setattr(dns.asyncresolver, "resolve", resolve)
    with pytest.raises(domain_day.DayError, match="DBL"):
        await domain_dbl.listed_domains(("mail.example",))


async def test_domain_nxdomain_is_logged_and_scan_continues(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    resolve = AsyncMock(side_effect=[dns.resolver.NXDOMAIN(), ["127.0.1.2"]])
    monkeypatch.setattr(dns.asyncresolver, "resolve", resolve)
    with caplog.at_level(logging.DEBUG, logger=domain_dbl.__name__):
        listed = await domain_dbl.listed_domains(("clear.example", "listed.example"))
    assert listed == ["listed.example"]
    assert resolve.await_args_list == [
        call("clear.example.dbl.spamhaus.org.", "A", lifetime=5.0),
        call("listed.example.dbl.spamhaus.org.", "A", lifetime=5.0),
    ]
    assert "NXDOMAIN" in caplog.text
    assert "clear.example" not in caplog.text
    assert "listed.example" not in caplog.text


async def test_domain_dns_timeout_propagates(monkeypatch: pytest.MonkeyPatch) -> None:
    resolve = AsyncMock(side_effect=dns.resolver.LifetimeTimeout())
    monkeypatch.setattr(dns.asyncresolver, "resolve", resolve)
    with pytest.raises(dns.resolver.LifetimeTimeout):
        await domain_dbl.listed_domains(("timeout.example",))


async def test_reply_kind_pass_waits_for_its_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    """Выключенный рубильник — проход вида ответа не грузит ни клиента модели, ни базу."""
    monkeypatch.setattr("backend.config.reply_kind.ENABLED", False)

    def boom() -> None:
        raise AssertionError("проход вида ответа пошёл при выключенном рубильнике")

    monkeypatch.setattr("backend.workers.reply_kind_jobs.run_pass", boom)

    await reaper.reply_kind()
