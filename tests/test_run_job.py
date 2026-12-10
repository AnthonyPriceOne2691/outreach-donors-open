"""Задача прогона из очереди — на настоящей базе.

До 24.09.2026 её не исполнял ни один тест: проверялось только, что задача
существует и что API ставит её в очередь. А задача падала на первой же
строке — ленивое чтение `run.settings` в асинхронной сессии (MissingGreenlet),
и ни один прогон с кнопки экрана не доходил до выдачи. Консольный прогон
шёл мимо задачи, поэтому все прогоны до этого дня проходили. Нашёл первый
тестовый прогон на проде.

Платные части подменены: вопрос теста — доходит ли задача до сбора и с тем
ли потолком, а не что вернёт Ahrefs.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from backend.config import filters
from backend.config.startup_checks import ConfigError
from backend.features.core import usage
from backend.features.core.domain import RunStatus, Stage
from backend.features.donors.verdict import Thresholds
from backend.features.runs.budget import CapExceededError, QuotaUnavailableError
from backend.features.runs.competitor_run import Prepared
from backend.features.runs.pipeline import RunDeps, RunRequest
from backend.features.runs.repository import RunRepository, unique_share_from
from backend.features.runs.thresholds import defaults
from backend.features.serp.modes import SerpMode
from backend.workers import run_job as jobs
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from tests.test_ahrefs_cap import known_key


class _Closable:
    async def aclose(self) -> None:
        return None

    async def dispose(self) -> None:
        return None


async def _no_heartbeat(*args: object, **kwargs: object) -> None:
    return None


@pytest.fixture
async def pipeline(monkeypatch: pytest.MonkeyPatch, session: AsyncSession) -> dict[str, Any]:
    """Задача работает в той же транзакции, что и тест, а сбор — подменён. Ключ Ahrefs
    известен — снимком, как от его ответа: потолок на старте считается от размера ключа."""
    await known_key(session, key_limit=100_000)
    seen: dict[str, Any] = {}

    async def execute(deps: RunDeps, request: RunRequest) -> SimpleNamespace:
        seen["request"] = request
        return SimpleNamespace(
            plan=SimpleNamespace(new=[], estimate=SimpleNamespace(total=0)),
            by_status={},
            spent_units=0,
        )

    monkeypatch.setattr(jobs, "execute_run", execute)
    monkeypatch.setattr(jobs, "heartbeat", _no_heartbeat)
    monkeypatch.setattr(jobs, "AhrefsClient", _Closable)

    def provider(_client: object, **kwargs: object) -> object:
        seen["provider"] = kwargs
        return object()

    monkeypatch.setattr(jobs, "build_provider", provider)
    monkeypatch.setattr(jobs, "create_async_engine", lambda dsn: _Closable())
    monkeypatch.setattr(
        jobs,
        "async_sessionmaker",
        lambda engine, **kw: async_sessionmaker(bind=session.bind, expire_on_commit=False),
    )
    return seen


async def test_queued_run_reaches_the_pipeline_with_its_own_cap(
    session: AsyncSession, pipeline: dict[str, Any]
) -> None:
    runs = RunRepository(session)
    settings = await runs.create_settings(
        defaults(),
        geo_top_n=filters.GEO_TOP_N,
        geo_min_share=filters.GEO_MIN_SHARE,
        metrics_ttl_days=filters.METRICS_TTL_DAYS,
        price_ttl_days=filters.PRICE_TTL_DAYS,
        units_cap=1234,
    )
    run = await runs.create_run(
        stage=Stage.DONORS,
        settings_id=settings.id,
        keywords=["home improvement write for us", "best cordless drill"],
        country="us",
        depth_pages=1,
    )
    await session.commit()

    result = await jobs._run(run.id)

    request = pipeline["request"]
    assert request.cap == 1234, "потолок обещан человеку при запуске и обязан доехать до сбора"
    assert request.settings_id == settings.id
    assert request.keywords == ["home improvement write for us", "best cordless drill"]
    assert request.country == "us"
    assert result["run"] == run.id


@pytest.mark.parametrize(
    ("stored", "bought"), [("standard", SerpMode.STANDARD), (None, SerpMode.LIVE)]
)
async def test_serp_is_bought_in_the_mode_the_run_was_queued_with(
    session: AsyncSession, pipeline: dict[str, Any], stored: str | None, bought: SerpMode
) -> None:
    """Режим — из строки прогона, тот, что человек видел в смете; пусто (прогон до
    14.10.2026) — умолчание сервиса, быстрый."""
    runs = RunRepository(session)
    settings = await runs.create_settings(
        defaults(),
        geo_top_n=filters.GEO_TOP_N,
        geo_min_share=filters.GEO_MIN_SHARE,
        metrics_ttl_days=filters.METRICS_TTL_DAYS,
        price_ttl_days=filters.PRICE_TTL_DAYS,
        units_cap=1234,
    )
    run = await runs.create_run(
        stage=Stage.DONORS, settings_id=settings.id, keywords=["k"], country="us", serp_mode=stored
    )
    await session.commit()

    await jobs._run(run.id)

    assert pipeline["provider"] == {"mode": bought}


class TestCeilingAtStart:
    """Потолок прогона считается при старте задачи, а не при нажатии (аудит 10.10.2026, №2).

    С нажатия он был остатком капа на ту минуту: два прогона, поставленные подряд, получали
    каждый весь остаток, единственный воркер шёл ими по очереди, и второй тратил ещё раз то,
    что уже съел первый, — до двух капов за цикл на ключе, общем с соседней системой.
    """

    async def test_an_unknown_key_waits_and_does_not_reach_the_pipeline(
        self, session: AsyncSession, pipeline: dict[str, Any]
    ) -> None:
        """Снимка ключа нет — потолок считать не от чего: прогон ждёт ответа Ahrefs (сбой,
        повтор поможет), а не уходит в сбор с нулём или с умолчанием."""
        await session.execute(text("DELETE FROM ahrefs_key_snapshot"))
        run = await _queued_run(session, cap=1_234)

        with pytest.raises(QuotaUnavailableError, match="размер ключа неизвестен"):
            await jobs._run(run.id)

        assert "request" not in pipeline

    @pytest.fixture(autouse=True)
    async def month_cap(self, session: AsyncSession, pipeline: dict[str, Any]) -> None:
        """Кап — ключ на 20 000: снимок поверх того, что положил `pipeline`."""
        await known_key(session, key_limit=20_000)

    async def test_second_run_gets_only_what_the_first_left(
        self, session: AsyncSession, pipeline: dict[str, Any]
    ) -> None:
        """Оба поставлены при остатке в 20 000, первый его и потратил."""
        first = await _queued_run(session, cap=20_000)
        second = await _queued_run(session, cap=20_000)
        usage.record(session, operation="batch_metrics", units=20_000, run_id=first.id)
        first.status = RunStatus.DONE
        await session.commit()

        await jobs._run(second.id)

        assert pipeline["request"].cap == 0

    async def test_promise_of_a_live_run_is_not_spent_twice(
        self, session: AsyncSession, pipeline: dict[str, Any]
    ) -> None:
        """Идущий прогон обещал 6 000 и потратил 1 000: свободно 20 000 − 1 000 − 5 000."""
        live = await _queued_run(session, cap=20_000)
        live.status, live.estimated_units = RunStatus.RUNNING, 6_000
        usage.record(session, operation="batch_metrics", units=1_000, run_id=live.id)
        second = await _queued_run(session, cap=20_000)
        await session.commit()

        await jobs._run(second.id)

        assert pipeline["request"].cap == 14_000

    async def test_a_resumed_run_does_not_hold_budget_against_itself(
        self, session: AsyncSession, pipeline: dict[str, Any]
    ) -> None:
        """Продолжение после смерти воркера: своё обещание — не соперник, потраченное им
        уже в таблице расхода. Свободно 20 000 − 2 000."""
        run = await _queued_run(session, cap=20_000)
        run.status, run.estimated_units = RunStatus.RUNNING, 6_000
        usage.record(session, operation="batch_metrics", units=2_000, run_id=run.id)
        await session.commit()

        await jobs._run(run.id)

        assert pipeline["request"].cap == 18_000

    @pytest.mark.parametrize(("promised", "funnel"), [(20_000, 17_000), (10_000, 7_000)])
    async def test_lists_of_past_attempts_are_taken_from_the_promise_not_twice_from_the_month(
        self, session: AsyncSession, pipeline: dict[str, Any], promised: int, funnel: int
    ) -> None:
        """Прогон по конкурентам продолжается после смерти воркера с сохранёнными кандидатами.
        Списки прошлой попытки (3 000) уже в журнале: остаток капа их учёл сам (20 000 −
        3 000), из обещанного они вычитаются здесь. Обещано 20 000 — упор в месяц, воронке
        17 000: вычти их второй раз, прогон встал бы на продолжении с оплаченными списками на
        руках. Обещано 10 000 — упор в обещанное, воронке 7 000, а не все 10 000."""
        run = await _queued_run(session, cap=promised)
        listed = {"rows": [["example.org", 40.0]], "units": 3_000, "per_row": 14}
        run.competitors = {
            "targets": ["example.com"],
            "depth": 100,
            "fetched": {"example.com": listed},
            "skipped": {},
            "units": 3_000,
        }
        run.candidates = {"hosts": ["example.org"], "keywords": 0, "results": 1}
        run.status, run.estimated_units = RunStatus.RUNNING, 9_000
        usage.record(session, operation="refdomains", units=3_000, run_id=run.id)
        await session.commit()

        result = await jobs._run(run.id)

        assert pipeline["request"].cap == funnel
        assert pipeline["request"].spent_before == 3_000, "смета прогона — со списками"
        assert result["estimated_units"] == 9_000, "итог задачи называет смету со списками"

    async def test_the_promise_stays_the_upper_bound(
        self, session: AsyncSession, pipeline: dict[str, Any]
    ) -> None:
        """Месяц свободен — потолок тот, что обещан человеку при нажатии, не выше."""
        run = await _queued_run(session, cap=1_234)

        await jobs._run(run.id)

        assert pipeline["request"].cap == 1_234


async def test_the_run_collects_with_its_own_thresholds(
    session: AsyncSession, pipeline: dict[str, Any]
) -> None:
    """Пороги сбора — из строки настроек прогона, а не умолчания конфига (аудит 10.10.2026):
    правка на экране «Пороги» иначе не доходила до сбора, и вердикт прогона не объяснялся
    его же `settings_id`."""
    own = Thresholds(min_dr=77, min_org_traffic=7_007, min_refdomains=707, min_keywords=770)
    run = await _queued_run(session, thresholds=own)

    await jobs._run(run.id)

    assert pipeline["request"].thresholds == own


# --- исход прогона — в самом прогоне ---------------------------------------


async def _queued_run(
    session: AsyncSession, *, cap: int = 3000, thresholds: Thresholds | None = None
) -> Any:
    runs = RunRepository(session)
    settings = await runs.create_settings(
        thresholds or defaults(),
        geo_top_n=filters.GEO_TOP_N,
        geo_min_share=filters.GEO_MIN_SHARE,
        metrics_ttl_days=filters.METRICS_TTL_DAYS,
        price_ttl_days=filters.PRICE_TTL_DAYS,
        units_cap=cap,
    )
    run = await runs.create_run(
        stage=Stage.DONORS, settings_id=settings.id, keywords=["a"], country="de", depth_pages=1
    )
    await session.commit()
    return run


@pytest.fixture
def failing(monkeypatch: pytest.MonkeyPatch, pipeline: dict[str, Any]) -> dict[str, Any]:
    """Сбор падает тем, что задаст тест; настройки считаются в порядке."""
    monkeypatch.setattr(jobs, "check_collect", lambda: None)

    def fail_with(error: Exception) -> None:
        async def execute(deps: RunDeps, request: RunRequest) -> None:
            raise error

        monkeypatch.setattr(jobs, "execute_run", execute)

    return {"fail_with": fail_with}


async def test_cap_refusal_closes_the_run_with_its_reason(
    session: AsyncSession, failing: dict[str, Any]
) -> None:
    """Потолок — решение человека, а не сбой: прогон закрывается сразу, без
    исключения и без перезапусков. 24.09.2026 прогон вместо этого падал,
    перезапускался дважды, а в записи стояло «воркер умер»."""
    run = await _queued_run(session)
    failing["fail_with"](
        CapExceededError("Прогон обойдётся в 4000 юнитов, доступно 3000. Новых доменов 50 из 60")
    )

    result = await jobs._search(run.id)
    await session.refresh(run)

    assert run.status is RunStatus.STOPPED
    assert run.stats["причина"] == (
        "остановлен: Прогон обойдётся в 4000 юнитов, доступно 3000. Новых доменов 50 из 60"
    ), "сообщение потолка говорит, что делать, — имя класса экрану не нужно (25.09.2026)"
    assert "CapExceededError" in run.stats["failure"], "а журналу нужно: по нему ищут"
    assert result["refused"]


async def test_stopped_run_carries_what_it_spent(
    session: AsyncSession, failing: dict[str, Any]
) -> None:
    """Отказ мимо закрытия прогона (смета, списки, потолок) — факт по журналу: прогон,
    остановленный после оплаченных списков конкурентов, не выглядит бесплатным."""
    run = await _queued_run(session)
    usage.record(session, operation="refdomains", units=700, run_id=run.id)
    await session.commit()
    failing["fail_with"](CapExceededError("Прогон обойдётся в 4000 юнитов, доступно 3000"))

    await jobs._search(run.id)
    await session.refresh(run)

    assert run.status is RunStatus.STOPPED
    assert run.actual_units == 700


async def test_competitor_run_stopped_before_the_funnel_keeps_its_lists_journal(
    session: AsyncSession, failing: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Прогон по конкурентам встал посреди списков: в отчёте — что пришло и почём, кто
    пропущен и почему, а не пустота, как будто списков не покупали."""
    run = await _queued_run(session)
    listed = {"rows": [["example.org", 40.0]], "units": 700, "per_row": 14}
    run.competitors = {
        "targets": ["example.com", "example.net", "example.co.uk"],
        "depth": 100,
        "fetched": {"example.com": listed},
        "skipped": {"example.net": "Ahrefs не принял этот домен (код 404)"},
        "units": 750,
    }
    await session.commit()

    async def refused(*_args: object, **_kwargs: object) -> Prepared:
        raise CapExceededError("Списки конкурентов обойдутся до 9 000 юнитов")

    monkeypatch.setattr(jobs, "prepare", refused)

    await jobs._search(run.id)
    await session.refresh(run)

    source = run.stats["source"]
    assert source["targets"] == [{"target": "example.com", "rows": 1, "units": 700, "per_row": 14}]
    assert source["skipped"] == [
        {"target": "example.net", "reason": "Ahrefs не принял этот домен (код 404)"}
    ]


async def test_heartbeat_beats_before_the_competitor_lists(
    session: AsyncSession, pipeline: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Списки конкурентов платные и идут до воронки: пульс прогона бьётся уже тогда, иначе
    живой прогон со списками выглядел бы для разбора мёртвым."""
    beats: list[int] = []
    seen: dict[str, bool] = {}

    async def beat(_runs: object, run_id: int) -> None:
        beats.append(run_id)

    async def lists(*_args: object, cap: int, **_kwargs: object) -> Prepared:
        await asyncio.sleep(0)
        seen["beating"] = bool(beats)
        return Prepared(None, cap)

    monkeypatch.setattr(jobs, "heartbeat", beat)
    monkeypatch.setattr(jobs, "prepare", lists)
    run = await _queued_run(session)

    await jobs._run(run.id)

    assert seen == {"beating": True}


async def test_unexpected_failure_is_written_and_still_raised(
    session: AsyncSession, failing: dict[str, Any]
) -> None:
    """Неожиданное падение пробрасывается — очередь и разбор должны его
    видеть, — но причина лежит в прогоне уже сейчас, а не через три минуты."""
    run = await _queued_run(session)
    failing["fail_with"](RuntimeError("провайдер лёг"))

    with pytest.raises(RuntimeError):
        await jobs._search(run.id)
    await session.refresh(run)

    assert run.stats["причина"] == "сбой, будет продолжен: провайдер лёг"
    assert run.stats["failure"] == "RuntimeError: провайдер лёг"
    assert run.status is not RunStatus.STOPPED, "решение о повторе — за разбором"


async def test_foreign_failure_is_named_in_general_words(
    session: AsyncSession, failing: dict[str, Any]
) -> None:
    """Чужое исключение говорит по-английски и для разработчика: на экран —
    общие слова и имя класса в скобках, полный текст — рядом, для поиска."""
    run = await _queued_run(session)
    failing["fail_with"](httpx.ReadTimeout("The read operation timed out"))

    with pytest.raises(httpx.ReadTimeout):
        await jobs._search(run.id)
    await session.refresh(run)

    assert run.stats["причина"] == "сбой, будет продолжен: техническая ошибка (ReadTimeout)"
    assert run.stats["failure"] == "ReadTimeout: The read operation timed out"


async def test_config_refusal_does_not_reach_the_pipeline(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, pipeline: dict[str, Any]
) -> None:
    run = await _queued_run(session)

    def broken() -> None:
        raise ConfigError("SERP_LOGIN пуст — выдачу покупать не на что")

    monkeypatch.setattr(jobs, "check_collect", broken)

    await jobs._search(run.id)
    await session.refresh(run)

    assert "request" not in pipeline, "с неверной настройкой сбор не начинается"
    assert run.status is RunStatus.STOPPED
    assert run.stats["причина"] == "остановлен: SERP_LOGIN пуст — выдачу покупать не на что"


# --- доля уникальных доменов для сметы до запуска ---------------------------


def test_unique_share_takes_the_worst_recent_run() -> None:
    history = [
        {"serp_results": 100, "unique_hosts": 80},  # 0,8
        {"serp_results": 1000, "unique_hosts": 600},  # 0,6
        {"serp_results": 500, "unique_hosts": 100},  # 0,2 — старый замер
    ]
    assert unique_share_from(history, 0.5) == pytest.approx(80 / 100)


def test_tiny_runs_do_not_count_and_no_history_gives_default() -> None:
    assert unique_share_from([{"serp_results": 3, "unique_hosts": 3}], 0.85) == 0.85
    assert unique_share_from([], 0.85) == 0.85
    assert unique_share_from([{"serp_results": 40}], 0.85) == 0.85
