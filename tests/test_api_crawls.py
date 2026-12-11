"""Обходы Этапа 2 через экран: кого можно обойти, запуск, ход.

Очередь подменена: живую постановку забрали бы старые воркеры на машине
разработчика. Проверяется то, ради чего экран: обходят только доноров
со свежей ценой — и сервер говорит «почему нет», а не молчит; второй
обход того же донора не заводится; каждый запуск — в журнале.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from backend.api.crawls import routes
from backend.features.core.domain import AuditAction, CrawlStatus, UserRole
from backend.features.core.models.access import AuditLogModel, UserModel
from backend.features.core.models.crawl import CrawlRunModel
from backend.features.core.models.donor import DonorModel
from backend.features.donors.manual_price import enter_host, manual_price
from backend.features.replies.repository import ReplyRepository
from backend.shared.crawl_marks import Held
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from tests.conftest import bearer, make_donor

MakeUser = Callable[..., Awaitable[UserModel]]
SignIn = Callable[..., Awaitable[str]]

FRESH = "fresh.example.test"
STALE = "stale.example.test"


@pytest.fixture(autouse=True)
def queue(monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, str | None]]:
    put: list[tuple[int, str | None]] = []

    def enqueue(run_id: int, job_id: str | None = None) -> str:
        put.append((run_id, job_id))
        return job_id or "x"

    monkeypatch.setattr(routes, "enqueue_crawl", enqueue)
    monkeypatch.setattr(routes, "workers_alive", lambda **_: 4)
    monkeypatch.setattr(routes, "crawlers_held", lambda **_: Held(0))
    monkeypatch.setattr(routes, "job_positions", lambda *_args, **_kwargs: {})
    return put


@pytest.fixture
async def donors(session: AsyncSession) -> None:
    """Донор со свежей ценой и донор с протухшей."""
    now = datetime.now(UTC)
    for host, priced_at in ((FRESH, now - timedelta(days=3)), (STALE, now - timedelta(days=400))):
        domain = await make_donor(session, host)
        donor = (
            await session.execute(select(DonorModel).where(DonorModel.domain_id == domain.id))
        ).scalar_one()
        donor.last_price, donor.last_price_at = Decimal("150.00"), priced_at
    await session.commit()


@pytest.fixture
async def operator(make_user: MakeUser, sign_in: SignIn) -> str:
    await make_user("оператор@site-sample.com", role=UserRole.OPERATOR)
    return await sign_in("оператор@site-sample.com")


@pytest.fixture
async def viewer(make_user: MakeUser, sign_in: SignIn) -> str:
    await make_user("смотрит@site-sample.com", permissions={"run": False})
    return await sign_in("смотрит@site-sample.com")


async def test_who_may_see_and_start(client: AsyncClient, viewer: str, donors: None) -> None:
    assert (await client.get("/api/crawls/targets")).status_code == 403
    assert (await client.get("/api/crawls", headers=bearer(viewer))).status_code == 200
    refused = await client.post("/api/crawls", json={"hosts": [FRESH]}, headers=bearer(viewer))
    assert refused.status_code == 403


async def test_targets_are_fresh_priced_donors_with_their_last_crawl(
    client: AsyncClient, operator: str, donors: None, session: AsyncSession
) -> None:
    session.add(
        CrawlRunModel(host=FRESH, status=CrawlStatus.RUNNING, pages_opened=340, articles=300)
    )
    await session.commit()

    body = (await client.get("/api/crawls/targets", headers=bearer(operator))).json()

    assert [donor["host"] for donor in body["donors"]] == [FRESH]
    donor = body["donors"][0]
    assert donor["price"] == 150.0
    assert donor["crawl"]["status"] == "running"
    assert (donor["crawl"]["pages"], donor["crawl"]["max_pages"]) == (340, body["max_pages"])
    assert (body["stale_price"], body["no_price"], body["supplier"]) == (1, 0, 0)
    assert body["workers"] == 4
    assert (body["held"], body["held_reason"]) == (0, None)


async def test_copies_held_by_the_load_gate_are_named_with_the_reason(
    client: AsyncClient,
    operator: str,
    donors: None,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Сторож нагрузки держит копии — экран говорит, сколько и почему, и у ждущего обхода
    тоже: свободный обходчик при занятой машине — не «вот-вот начнётся». Redis не ответил —
    молчит (`None`), а не «никого не держит»."""
    session.add(CrawlRunModel(host=FRESH, status=CrawlStatus.QUEUED, job_id="crawl-1"))
    await session.commit()
    monkeypatch.setattr(routes, "job_positions", lambda *_args, **_kwargs: {"crawl-1": 0})
    why = "свободно 1,2 ядра, а новому обходу нужно 1,75 (0,75 на обход и 1 в запас)"
    monkeypatch.setattr(routes, "crawlers_held", lambda **_: Held(3, why))

    targets = (await client.get("/api/crawls/targets", headers=bearer(operator))).json()
    recent = (await client.get("/api/crawls", headers=bearer(operator))).json()
    monkeypatch.setattr(routes, "crawlers_held", lambda **_: None)
    unknown = (await client.get("/api/crawls/targets", headers=bearer(operator))).json()

    assert (targets["held"], targets["held_reason"]) == (3, why)
    assert (recent["held"], recent["held_reason"]) == (3, why)
    [waiting] = recent["rows"]
    assert (waiting["place"]["held"], waiting["place"]["held_reason"]) == (3, why)
    assert (unknown["held"], unknown["held_reason"]) == (None, None)
    [donor] = [row for row in unknown["donors"] if row["host"] == FRESH]
    assert (donor["crawl"]["place"]["held"], donor["crawl"]["place"]["held_reason"]) == (None, None)


async def test_a_domain_rejected_by_a_person_is_neither_offered_nor_queued(
    client: AsyncClient,
    operator: str,
    donors: None,
    session: AsyncSession,
    queue: list[tuple[int, str | None]],
) -> None:
    """Проверка QA 10.10.2026: домен, отклонённый человеком уже с ценой, стоял
    в списке «кого обходить», «Обойти …» нажималось, а «без цены» считало
    недонорами. Не донор — не предлагается, не считается и не ставится запросом
    мимо экрана."""
    rejected = await make_donor(session, "rejected.example.test", review="rejected")
    donor = (
        await session.execute(select(DonorModel).where(DonorModel.domain_id == rejected.id))
    ).scalar_one()
    donor.last_price, donor.last_price_at = Decimal("150.00"), datetime.now(UTC)
    await make_donor(session, "waits.example.test", review=None)
    await session.commit()

    body = (await client.get("/api/crawls/targets", headers=bearer(operator))).json()

    assert [row["host"] for row in body["donors"]] == [FRESH]
    assert (body["stale_price"], body["no_price"], body["supplier"]) == (1, 0, 0)

    response = await client.post(
        "/api/crawls", json={"hosts": ["rejected.example.test"]}, headers=bearer(operator)
    )

    started = response.json()
    assert response.status_code == 200, started
    assert started["queued"] == {}
    assert started["refused"]["rejected.example.test"].startswith("не принятый донор")
    assert queue == []


async def test_a_row_says_the_currency_and_where_the_price_came_from(
    client: AsyncClient, operator: str, donors: None, session: AsyncSession
) -> None:
    """Конвертации нет, и «150» без валюты читалось долларами, даже названное в евро;
    ручная цена — с пометкой: видно, на чём держится «мы дешевле». У цены, записанной
    до 07.10.2026, источника нет — тогда её давал только ответ."""
    replied = await make_donor(session, "replied.example.test")
    await ReplyRepository(session).store_price(
        domain_id=replied.id, price=Decimal("120.00"), currency="EUR", offers=None
    )
    await enter_host(
        session,
        "example.com",
        manual_price("90", "USD", "прайс агентства", by="anna@ours.example.test"),
    )
    await session.commit()

    body = (await client.get("/api/crawls/targets", headers=bearer(operator))).json()

    rows = {row["host"]: (row["price"], row["currency"], row["source"]) for row in body["donors"]}
    assert rows == {
        FRESH: (150.0, None, None),
        "replied.example.test": (120.0, "EUR", "reply"),
        "example.com": (90.0, "USD", "manual"),
    }


async def test_start_queues_fresh_and_names_the_rest(
    client: AsyncClient,
    operator: str,
    donors: None,
    session: AsyncSession,
    queue: list[tuple[int, str | None]],
) -> None:
    response = await client.post(
        "/api/crawls",
        json={"hosts": [f"www.{FRESH}", STALE, "nobody.example.test"]},
        headers=bearer(operator),
    )

    body = response.json()
    assert response.status_code == 200, body
    assert list(body["queued"]) == [FRESH]
    assert body["refused"][STALE].startswith("цена старше")
    assert body["refused"]["nobody.example.test"].startswith("не принятый донор")
    run_id = body["queued"][FRESH]
    assert queue == [(run_id, queue[0][1])]
    assert queue[0][1] is not None
    assert queue[0][1].startswith(f"crawl-{run_id}-")
    journal = (await session.execute(select(AuditLogModel))).scalars().all()
    started = [row for row in journal if row.action is AuditAction.RUN_STARTED]
    assert [(row.target, row.details["донор"]) for row in started] == [(f"crawl:{run_id}", FRESH)]

    again = await client.post("/api/crawls", json={"hosts": [FRESH]}, headers=bearer(operator))
    assert again.json()["busy"] == [FRESH]

    listed = (await client.get("/api/crawls", headers=bearer(operator))).json()
    assert listed["active"] == 1
    assert [(row["host"], row["status"]) for row in listed["rows"]] == [(FRESH, "queued")]
    assert listed["rows"][0]["requested_by"] == "оператор@site-sample.com"


async def test_too_many_at_once_is_refused_in_words(client: AsyncClient, operator: str) -> None:
    hosts = [f"d{n}.example.test" for n in range(51)]

    response = await client.post("/api/crawls", json={"hosts": hosts}, headers=bearer(operator))

    assert response.status_code == 422
    assert "не больше 50 доноров" in response.text


async def test_nothing_to_crawl_says_what_to_do_first(client: AsyncClient, operator: str) -> None:
    body = (await client.get("/api/crawls/targets", headers=bearer(operator))).json()

    assert body["donors"] == []
    assert any("сначала прогон Этапа 1" in note for note in body["notes"])


async def test_a_crawl_line_says_how_many_pages_were_closed_to_us(
    client: AsyncClient, operator: str, donors: None, session: AsyncSession
) -> None:
    """Сверка ТЗ 11.10.2026: доля закрытых страниц лежала в записи обхода, а на панели
    «Обход доноров» её не было — «обойдён: 400 страниц» не отличал донора, отдавшего
    всё, от закрывшего от нас треть запросов. Доля — от всех запросов обхода, с их
    числом; у идущего обхода чисел ещё нет — пусто, а не ноль."""
    session.add(
        CrawlRunModel(
            host=FRESH,
            status=CrawlStatus.DONE,
            pages_opened=400,
            articles=380,
            stats={
                "requests": 480,
                "opened": 400,
                "blocked": 60,
                "errors": 20,
                "failure_share": 0.042,
            },
        )
    )
    session.add(CrawlRunModel(host=STALE, status=CrawlStatus.RUNNING, pages_opened=12))
    await session.commit()

    targets = (await client.get("/api/crawls/targets", headers=bearer(operator))).json()
    listed = (await client.get("/api/crawls", headers=bearer(operator))).json()

    crawl = targets["donors"][0]["crawl"]
    assert (crawl["blocked_share"], crawl["requests"]) == (0.125, 480)
    # Мера здоровья ТЗ — доля 403/429/5xx/таймаут в окне: запросов меньше окна —
    # окно и есть все запросы.
    assert (crawl["failure_share"], crawl["window"]) == (0.042, 480)
    assert (targets["health_window"], targets["slow_down_share"], targets["stop_share"]) == (
        500,
        0.1,
        0.3,
    )
    by_host = {row["host"]: (row["blocked_share"], row["requests"]) for row in listed["rows"]}
    assert by_host == {FRESH: (0.125, 480), STALE: (None, None)}


async def test_the_health_window_is_the_last_500_requests(
    client: AsyncClient, operator: str, donors: None, session: AsyncSession
) -> None:
    """Мера здоровья — доля 403/429/5xx и таймаутов в окне последних запросов: у длинного
    обхода это окно, а не все его запросы."""
    session.add(
        CrawlRunModel(
            host=FRESH,
            status=CrawlStatus.DONE,
            stats={"requests": 1200, "blocked": 12, "failure_share": 0.31},
        )
    )
    await session.commit()

    [row] = (await client.get("/api/crawls", headers=bearer(operator))).json()["rows"]

    assert (row["failure_share"], row["window"], row["requests"]) == (0.31, 500, 1200)


async def test_a_crawl_without_requests_has_no_share(
    client: AsyncClient, operator: str, donors: None, session: AsyncSession
) -> None:
    """Обход, не сделавший ни одного запроса (главная не открылась до счёта), и обход,
    записанный до замера здоровья, долю не выдумывают: «закрыто 0%» было бы неправдой."""
    session.add(CrawlRunModel(host=FRESH, status=CrawlStatus.DONE, stats={"requests": 0}))
    session.add(CrawlRunModel(host=STALE, status=CrawlStatus.DONE, stats={"links_found": 3}))
    await session.commit()

    listed = (await client.get("/api/crawls", headers=bearer(operator))).json()

    assert [(row["blocked_share"], row["requests"]) for row in listed["rows"]] == [
        (None, None),
        (None, None),
    ]


async def test_a_waiting_crawl_says_how_many_crawlers_are_busy_and_who_is_ahead(
    client: AsyncClient,
    operator: str,
    donors: None,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Много доноров разом (29.10.2026): часть пошла, остальные «в очереди», и не видно, когда
    дойдёт до них. У ждущего — сколько обходчиков занято из скольких и сколько обходов перед
    ним. Место — по порядку очереди задач, а не номеров: продолжение после выкатки встаёт
    в конец, хотя номер у него старый. Спрашивается место только показанных задач (29.10.2026);
    задача закрытого обхода, ещё лежащая в очереди, место занимает — обходчик её сразу отпустит."""
    session.add_all(
        [
            CrawlRunModel(host=FRESH, status=CrawlStatus.QUEUED, job_id="crawl-old"),
            CrawlRunModel(host=STALE, status=CrawlStatus.QUEUED, job_id="crawl-new"),
            CrawlRunModel(host="busy.example.test", status=CrawlStatus.RUNNING, job_id="crawl-up"),
        ]
    )
    await session.commit()
    waiting = ["crawl-new", "crawl-gone", "crawl-old"]
    asked: list[list[str]] = []

    def positions(job_ids: list[str], **_: object) -> dict[str, int]:
        asked.append(sorted(job_ids))
        return {job: waiting.index(job) for job in job_ids if job in waiting}

    monkeypatch.setattr(routes, "job_positions", positions)

    listed = (await client.get("/api/crawls", headers=bearer(operator))).json()
    targets = (await client.get("/api/crawls/targets", headers=bearer(operator))).json()

    places = {row["host"]: row["place"] for row in listed["rows"]}
    assert places == {
        STALE: {"busy": 1, "workers": 4, "ahead": 0, "held": 0, "held_reason": None},
        FRESH: {"busy": 1, "workers": 4, "ahead": 2, "held": 0, "held_reason": None},
        "busy.example.test": None,
    }
    [fresh] = [donor for donor in targets["donors"] if donor["host"] == FRESH]
    assert fresh["crawl"]["place"] == {
        "busy": 1,
        "workers": 4,
        "ahead": 2,
        "held": 0,
        "held_reason": None,
    }
    assert asked[0] == ["crawl-new", "crawl-old"]


async def test_a_silent_queue_leaves_the_place_but_not_the_busy_crawlers(
    client: AsyncClient,
    operator: str,
    donors: None,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Очередь не ответила — места нет, но занятые обходчики — из базы, и экран не падает."""
    session.add(CrawlRunModel(host=FRESH, status=CrawlStatus.QUEUED, job_id="crawl-1"))
    session.add(CrawlRunModel(host=STALE, status=CrawlStatus.DONE))
    await session.commit()
    monkeypatch.setattr(routes, "job_positions", lambda *_args, **_kwargs: None)

    rows = (await client.get("/api/crawls", headers=bearer(operator))).json()["rows"]

    assert {row["host"]: row["place"] for row in rows} == {
        FRESH: {"busy": 0, "workers": 4, "ahead": None, "held": 0, "held_reason": None},
        STALE: None,
    }
