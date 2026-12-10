"""Гонки сбора сегмента, когда долгие задачи продаж слушают два воркера, — на настоящей базе.

- **Один домен у прогонов двух гипотез** (`segment_leads`): замок домена берётся без ожидания —
  проход второго прогона домен откладывает (`PUT_OFF`), остальным заводит лидов и не ждёт чужих
  запросов к сети; сайт остаётся в «ждут» со строкой «занято другим прогоном», и следующий проход
  берёт его сам: лид первого закоммичен — «компания уже в работе», откатился — свой лид.
- **Вставка доменов — по возрастанию на все пачки** (`ensure_domains`): у сбора и у загрузки
  базы порядок один, и две вставки не ждут друг друга по кругу (40P01); кандидаты — порядком выдачи.
- **Сбой записи доменов и кандидатов после оплаты выдачи** — расход записан коммитом до повтора:
  повтор по номерам задач второй раз не платит, быстрый режим платит и говорит это заранее.
- **Два прогона одной гипотезы вставляют кандидатов по очереди** (`segment_serp.CANDIDATES_LOCK`).

Домены выдуманы.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from backend.features.contacts.mx import MailRoute
from backend.features.core.domain import ContactSource
from backend.features.core.models.domain import DomainModel
from backend.features.core.models.donor import ContactModel
from backend.features.core.models.ops import UsageRecordModel
from backend.features.donors.repository import DonorRepository
from backend.features.runs.planning import Candidates
from backend.features.sales import (
    cleaning,
    company_hold,
    deferred,
    intake,
    segment_again,
    segment_jobs,
    segment_leads,
    segment_serp,
    segment_waits,
)
from backend.features.sales.models import SalesHypothesisModel
from backend.features.sales.segment_jobs import SEGMENT_JOB, segment_job_id
from backend.features.sales.segment_models import (
    Lane,
    SalesSegmentCandidateModel,
    SalesSegmentRunModel,
)
from backend.features.sales.segment_report import run_view
from backend.features.sales.segment_run import Again, again
from backend.features.sales.verifier import FixtureVerifier
from backend.features.serp.modes import SerpMode
from backend.features.serp.protocol import SerpResult, SerpWatch
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from tests.committed_db import committed_sessions
from tests.test_sales_intake import _hypothesis, _preview
from tests.test_sales_segment_progress import Queued, rows
from tests.test_sales_segment_run import KEYWORD, SHOP, Serp, hypothesis, make_run
from tests.test_sales_verify_again import Later
from tests.test_send_race import MEETING

Candidate = SalesSegmentCandidateModel
Run = SalesSegmentRunModel

#: Домен второй гипотезы, которого у первой нет. Хосты — свои регистрируемые домены: поддомены
#: одного (`*.example.com`) нормализация сводит в один домен.
PARTS = "velo-parts-race-sample.com"
#: Срок прохода по сроку после прохода, который отложил домен (`SALES_SEGMENT_AGAIN_MIN`).
LEAST = timedelta(minutes=30)
#: Итог сайта, чью компанию занял лид первой гипотезы.
IN_WORK = "компания уже в работе гипотезы «сайты EN» — адрес не ищем, лида не заводим"
#: Хосты выдачи в обратном порядке — на три пачки по два.
BACKWARDS = [f"velo-{letter}-race-sample.com" for letter in "fedcba"]


@pytest.fixture(autouse=True)
def _mail_is_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    """Почту принимают все домены — ступень MX очистки без DNS."""

    async def route(_host: str, **_kwargs: object) -> MailRoute:
        return MailRoute.MX

    monkeypatch.setattr(cleaning, "mail_route", route)


@pytest.fixture
async def factory() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    async with committed_sessions() as made:
        yield made


def _run(owner: SalesHypothesisModel) -> Run:
    return Run(
        hypothesis_id=owner.id,
        keywords=["купить горный велосипед"],
        country="us",
        language="en",
        depth_pages=1,
        mode="enforce",
        estimate={},
        report={},
        created_by="seller@ours.example.test",
    )


@dataclass(frozen=True, slots=True)
class Seeded:
    first: int
    second: int
    domains: dict[str, int]


async def _two_hypotheses(factory: async_sessionmaker[AsyncSession]) -> Seeded:
    """Прогон первой гипотезы принял магазин, прогон второй — магазин и запчасти; у обоих доменов
    в `contacts` есть живой адрес — лид заводится без поиска."""
    async with factory() as session:
        first, second = SalesHypothesisModel(name="сайты EN"), SalesHypothesisModel(name="сайты DE")
        session.add_all([first, second])
        await session.flush()
        domains = {host: DomainModel(host=host) for host in (SHOP, PARTS)}
        session.add_all(domains.values())
        await session.flush()
        for host, domain in domains.items():
            session.add(
                ContactModel(domain_id=domain.id, email=f"info@{host}", source=ContactSource.PAGE)
            )
        runs = [_run(first), _run(second)]
        session.add_all(runs)
        await session.flush()
        accepted = [(runs[0], SHOP), (runs[1], SHOP), (runs[1], PARTS)]
        for run, host in accepted:
            session.add(
                Candidate(
                    run_id=run.id,
                    hypothesis_id=run.hypothesis_id,
                    domain_id=domains[host].id,
                    lane=Lane.ACCEPT,
                )
            )
        await session.commit()
        return Seeded(runs[0].id, runs[1].id, {host: d.id for host, d in domains.items()})


async def _lead_hosts(session: AsyncSession, run_id: int) -> set[str]:
    """Домены сайтов прогона, у которых есть лид."""
    found = await session.scalars(
        select(DomainModel.host)
        .join(Candidate, Candidate.domain_id == DomainModel.id)
        .where(Candidate.run_id == run_id, Candidate.lead_id.is_not(None))
    )
    return set(found.all())


async def _fresh(session: AsyncSession, run_id: int) -> Run:
    found = await session.get(Run, run_id, populate_existing=True)
    assert found is not None
    return found


# --- один домен у прогонов двух гипотез ------------------------------------------------------------


@pytest.mark.parametrize("first_commits", [True, False], ids=["first-commits", "first-rolls-back"])
async def test_a_domain_held_by_another_run_is_put_off_and_the_next_pass_takes_it(
    factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    first_commits: bool,
) -> None:
    """Заведение первого прогона держит замок магазина до своего коммита — а оно ходит к проверке
    адреса. Проход второго не ждёт: запчастям — лид, магазин отложен — «ждут», строка «занято
    другим прогоном» со сроком прохода, который возьмёт его сам. Дальше — проход по сроку без
    ручных действий: лид первого закоммичен — у второго «компания уже в работе», откатился —
    второй заводит своего."""
    later = Later()
    monkeypatch.setattr(deferred, "sales_bulk_queue", lambda: later)
    seeded = await _two_hypotheses(factory)
    caplog.set_level(logging.INFO, logger=segment_leads.logger.name)

    async with factory() as holder, factory() as passer:
        first = await _fresh(holder, seeded.first)
        assert (await segment_leads.make_leads(holder, first, FixtureVerifier()))["created"] == 1

        second = await _fresh(passer, seeded.second)
        made = await asyncio.wait_for(
            segment_leads.make_leads(passer, second, FixtureVerifier()), MEETING
        )
        await passer.commit()

        assert made["created"] == 1
        assert await _lead_hosts(passer, seeded.second) == {PARTS}
        assert segment_leads.put_off(second.report) == [seeded.domains[SHOP]]
        moment = segment_leads.put_off_at(second.report)
        assert moment is not None
        view = await run_view(passer, seeded.second)
        assert view is not None
        assert view.waiting_address == 1  # магазин — в «ждут»
        assert [(w.words, w.count, w.at, w.again) for w in view.waits] == [
            (segment_waits.PUT_OFF, 1, moment + LEAST, True)
        ]
        assert [(o.what, o.count, o.searches) for o in view.offers] == [
            (segment_waits.ADDRESSES, 1, 0)
        ]
        assert await segment_again.next_at(passer, seeded.second) == moment + LEAST
        said = [
            (record.getMessage(), getattr(record, "busy", None))
            for record in caplog.records
            if record.name == segment_leads.logger.name
        ]
        assert (
            "сбор продаж: занято другим прогоном — сайты отложены до следующего прохода",
            1,
        ) in said

        if first_commits:
            await holder.commit()
        else:
            await holder.rollback()

    async with factory() as session:
        due = await segment_jobs.put_due(session, later, seeded.second, now=datetime.now(UTC))
        if first_commits:
            assert due == {"run": seeded.second, "skipped": segment_jobs.NOTHING_DUE}
            assert later.enqueued == []
            assert await company_hold.held_in_run(session, seeded.second) == {IN_WORK: 1}
            assert await _lead_hosts(session, seeded.second) == {PARTS}
            assert await segment_again.next_at(session, seeded.second) is None
            return
        assert later.enqueued == [
            (SEGMENT_JOB, (seeded.second, Again.DUE.value), segment_job_id(seeded.second))
        ]
        await again(session, seeded.second, FixtureVerifier(), Again.DUE)
        second = await _fresh(session, seeded.second)
        assert await _lead_hosts(session, seeded.second) == {PARTS, SHOP}
        assert await _lead_hosts(session, seeded.first) == set()
        assert segment_leads.PUT_OFF not in second.report
        view = await run_view(session, seeded.second)
        assert view is not None
        assert (view.waiting_address, view.waits) == (0, [])


async def test_a_put_off_site_whose_company_another_run_took_waits_for_nothing(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    """Запись об отложенном домене осталась, а компанию занял лид другого прогона: сайт уже не
    ждёт — ни строки «занято», ни числа у кнопки, ни срока прохода (иначе задача на срок вставала
    бы впустую снова и снова)."""
    seeded = await _two_hypotheses(factory)
    async with factory() as session:
        first = await _fresh(session, seeded.first)
        await segment_leads.make_leads(session, first, FixtureVerifier())
        second = await _fresh(session, seeded.second)
        second.report = {
            segment_leads.PUT_OFF: {
                "domains": [seeded.domains[SHOP]],
                "at": datetime.now(UTC).isoformat(),
            }
        }
        await session.commit()

        assert await segment_leads.put_off_waiting(session, second) == 0
        assert await segment_again.next_at(session, seeded.second) is None
        view = await run_view(session, seeded.second)
        assert view is not None
        assert view.waits == []


@pytest.mark.parametrize(
    "record",
    [None, "domains", {"domains": "7"}, {"domains": [7, "8"], "at": "вчера"}],
    ids=["none", "not-a-record", "not-a-list", "bad-moment"],
)
def test_an_unreadable_put_off_record_puts_off_nothing_it_cannot_read(record: object) -> None:
    report = {} if record is None else {segment_leads.PUT_OFF: record}
    readable = record == {"domains": [7, "8"], "at": "вчера"}

    assert segment_leads.put_off(report) == ([7] if readable else [])
    assert segment_leads.put_off_at(report) is None


# --- вставка доменов — по возрастанию на все пачки ------------------------------------------------


async def test_new_domains_are_inserted_in_ascending_order(session: AsyncSession) -> None:
    """Общий `ensure_domains`: номера новым доменам — по возрастанию хоста, а не по порядку
    вызывающего; повтор хоста — один домен."""
    hosts = ["velo-c-race-sample.com", "velo-a-race-sample.com", "velo-b-race-sample.com"]

    found = await DonorRepository(session).ensure_domains([*hosts, hosts[1]])

    assert sorted(found, key=found.__getitem__) == sorted(hosts)


async def _numbered(session: AsyncSession, hosts: Sequence[str]) -> list[str]:
    """Хосты в порядке номеров их доменов."""
    found = await session.execute(select(DomainModel.host, DomainModel.id))
    ids = dict(found.tuples().all())
    return sorted(hosts, key=ids.__getitem__)


async def test_collection_inserts_domains_in_one_ascending_order_across_chunks(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Выдача — в обратном порядке на три пачки: номера доменов растут по алфавиту и через границу
    пачек (сортировка — до нарезки, а не только внутри пачки), а кандидаты — порядком выдачи: по
    нему идут судья и поиск адреса."""
    monkeypatch.setattr(segment_serp, "CHUNK", 2)
    results = [
        SerpResult(n + 1, f"https://{host}/catalog", f"Магазин {host}", f"О сайте {host}")
        for n, host in enumerate(BACKWARDS)
    ]
    run = await make_run(session, await hypothesis(session))

    await segment_serp.collect(session, run, Serp({KEYWORD: results}))

    assert await _numbered(session, BACKWARDS) == sorted(BACKWARDS)
    candidates = await session.scalars(
        select(DomainModel.host)
        .join(Candidate, Candidate.domain_id == DomainModel.id)
        .where(Candidate.run_id == run.id)
        .order_by(Candidate.id)
    )
    assert candidates.all() == BACKWARDS


async def test_a_loaded_base_inserts_domains_in_one_ascending_order_across_chunks(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Загрузка базы (экран и консоль) — тот же порядок вставки доменов, что у сбора."""
    monkeypatch.setattr(intake, "CHUNK", 2)
    found = _preview(tmp_path, "email\n" + "".join(f"info@{host}\n" for host in BACKWARDS))
    owner = await _hypothesis(session)

    assert await intake.load(session, found, owner.id, author_id=None) == len(BACKWARDS)

    assert await _numbered(session, BACKWARDS) == sorted(BACKWARDS)


# --- сбой после оплаты выдачи ---------------------------------------------------------------------


@dataclass
class Live(Queued):
    """Быстрый режим: номеров задач нет, каждый вызов покупает выдачу заново."""

    mode: SerpMode = SerpMode.LIVE

    async def search(
        self,
        keywords: Sequence[str],
        country: str,
        *,
        depth_pages: int = 1,
        watch: SerpWatch | None = None,
    ) -> dict[str, list[SerpResult]]:
        self.spent += self.price * len(keywords) * depth_pages
        return {key: self.results.get(key, []) for key in keywords}


@pytest.mark.parametrize(
    ("provider", "words", "spent"),
    [
        (
            Queued(rows(SHOP), price=0.0045),
            "номера задач сохранены — следующий проход заберёт оплаченное по ним и второй раз "
            "не купит",
            [Decimal("0.0045")],
        ),
        (
            Live(rows(SHOP), price=0.0045),
            "у быстрого режима номеров задач нет — следующий проход купит её заново",
            [Decimal("0.0045"), Decimal("0.0045")],
        ),
    ],
    ids=["by-task-numbers", "live"],
)
async def test_a_database_failure_after_paying_for_the_serp_keeps_the_spend(
    factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    provider: Queued,
    words: str,
    spent: list[Decimal],
) -> None:
    """Выдача куплена, а запись доменов упала ошибкой базы (так падает взаимоблокировка):
    транзакция битая, и без отката расход не записать. Расход — строкой и в отчёте до повтора,
    слова — что будет со следующим проходом; повтор не удваивает оплаченное по номерам задач."""
    real = DonorRepository.ensure_domains
    calls: list[Sequence[str]] = []

    async def broken(self: DonorRepository, hosts: Sequence[str]) -> dict[str, int]:
        calls.append(hosts)
        if len(calls) == 1:
            await self._session.execute(text("SELECT 1 / 0"))
        return await real(self, hosts)

    monkeypatch.setattr(DonorRepository, "ensure_domains", broken)
    async with factory() as session:
        run = await make_run(session, await hypothesis(session))

        with pytest.raises(DBAPIError):
            await segment_serp.collect(session, run, provider)

        run = await _fresh(session, run.id)
        assert run.report["serp"]["cost_usd"] == pytest.approx(0.0045)
        assert run.report["progress"]["note"] == f"выдача упала после оплаты ($0,0045): {words}"
        assert not segment_serp.bought(run)

        found = await segment_serp.collect(session, run, provider)
        await session.commit()

        assert found["cost_usd"] == pytest.approx(float(sum(spent)))
        assert found["paid_usd"] == pytest.approx(0.0045)
        rows_ = await session.scalars(
            select(UsageRecordModel.amount_usd)
            .where(UsageRecordModel.operation == segment_serp.SERP_OPERATION)
            .order_by(UsageRecordModel.id)
        )
        assert list(rows_) == spent


# --- кандидаты одной гипотезы — по очереди --------------------------------------------------------


def _found(*hosts: str) -> Candidates:
    return Candidates(
        hosts=list(hosts), keywords=1, results=len(hosts), empty_keywords=[], dropped=0
    )


#: Ждёт ли какое-то соединение базы теста рекомендательный замок (`pg_advisory_xact_lock`).
_ADVISORY_WAITS = text(
    "SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE datname = current_database() "
    "AND wait_event_type = 'Lock' AND wait_event = 'advisory')"
)


async def _waits_on_advisory(factory: async_sessionmaker[AsyncSession]) -> bool:
    """Ждёт ли соединение именно рекомендательный замок, а не строку или индекс, — до `MEETING`
    секунд. Каждый опрос — своей транзакцией: `pg_stat_activity` снимается раз на транзакцию."""
    async with factory() as watcher:
        for _ in range(MEETING * 20):
            waiting = await watcher.scalar(_ADVISORY_WAITS)
            await watcher.rollback()
            if waiting:
                return True
            await asyncio.sleep(0.05)
    return False


async def test_two_runs_of_one_hypothesis_insert_their_candidates_one_after_another(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    """Порядок кандидатов — порядок выдачи, и вставку не отсортировать: два прогона одной гипотезы
    вставляют их по очереди, под замком гипотезы до коммита выдачи. Ждущий ждёт только записи в
    базу — сеть первый прогон к этому времени уже прошёл. Домены заведены заранее: второй ждёт
    замка гипотезы, а не чужой незакоммиченной строки домена."""
    async with factory() as session:
        owner = SalesHypothesisModel(name="сайты EN")
        session.add(owner)
        session.add_all([DomainModel(host=SHOP), DomainModel(host=PARTS)])
        await session.flush()
        runs = [_run(owner), _run(owner)]
        session.add_all(runs)
        await session.commit()
        ids = [run.id for run in runs]

    async with factory() as first, factory() as second:
        assert await segment_serp._candidates(first, await _fresh(first, ids[0]), _found(SHOP)) == 1
        racing = asyncio.create_task(
            segment_serp._candidates(second, await _fresh(second, ids[1]), _found(PARTS, SHOP))
        )

        assert await _waits_on_advisory(factory)
        assert not racing.done()
        await first.commit()
        assert await asyncio.wait_for(racing, MEETING) == 1  # магазин гипотеза уже собрала
        await second.commit()
