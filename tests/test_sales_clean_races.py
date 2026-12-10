"""Очистка, когда долгие задачи продаж слушают две копии воркера, — на настоящей базе.

- **Лида держит другая задача** (перепроверка по сроку, другая очистка): проход его пропускает —
  Hunter за адрес второй раз не платится, исход той задачи не затирается (`clean_claim.claimed`).
- **Лида решила другая задача, пока проход ждал своей партии**: проход видит это под замком строки
  и лида пропускает.
- **Лид, заведённый в транзакции вызывающего** и ещё не записанный в базу, очищается как прежде.
- **Сборка письма очистку не ждёт**: «готовый», которого может взять очистка или перепроверка, —
  всегда с неподтверждённым адресом, и сборка ему не пишет (`unconfirmed.first_letter`); а исход с
  вердиктом срок перепроверки снимает (`cleaning._row`).

Адреса выдуманы.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest
from backend.config import sales as sales_cfg
from backend.features.contacts.mx import MailRoute
from backend.features.sales import cleaning, unconfirmed, verifier, verify_again, verify_again_jobs
from backend.features.sales.clean_report import Outcome
from backend.features.sales.models import (
    LeadSource,
    LeadStatus,
    SalesHypothesisModel,
    SalesLeadModel,
)
from backend.features.sales.verifier import FixtureVerifier, Verdict
from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from tests.committed_db import committed_sessions
from tests.test_sales_cleaning import NOW, Scripted, World
from tests.test_send_race import MEETING

#: Проверенный Hunter адрес — как его пишет очистка.
VALID = "hunter:valid"


@pytest.fixture(autouse=True)
def _mail_is_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    """Домен адреса принимает почту: ступень MX проверяется своими тестами."""

    async def route(_host: str, **_kwargs: object) -> MailRoute:
        return MailRoute.MX

    monkeypatch.setattr(cleaning, "mail_route", route)


@pytest.fixture(autouse=True)
def _month_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    """Месячный потолок проверок задан с запасом: здесь не о нём."""
    monkeypatch.setattr(sales_cfg, "VERIFIER_MONTH_CAP", "100000")


@pytest.fixture
async def world(session: AsyncSession) -> World:
    """Лиды одной гипотезы во внешней транзакции теста — без фиксаций."""
    hypothesis = SalesHypothesisModel(name="сайты EN")
    session.add(hypothesis)
    await session.flush()
    return World(session, hypothesis)


async def _two_leads(
    made: async_sessionmaker[AsyncSession], first: str, second: str
) -> tuple[int, int, int]:
    """Гипотеза и два её лида `new` — закоммичены: их видят обе задачи. (гипотеза, лид, лид)."""
    async with made() as setup:
        hypothesis = SalesHypothesisModel(name="сайты EN")
        setup.add(hypothesis)
        await setup.flush()
        world = World(setup, hypothesis)
        one, two = await world.lead(first), await world.lead(second)
        await setup.commit()
        return hypothesis.id, one.id, two.id


async def _row(made: async_sessionmaker[AsyncSession], lead_id: int) -> tuple[object, ...]:
    async with made() as check:
        found = await check.execute(
            select(SalesLeadModel.status, SalesLeadModel.verification_status).where(
                SalesLeadModel.id == lead_id
            )
        )
        return tuple(found.one())


async def test_a_lead_the_recheck_holds_is_skipped_and_hunter_is_paid_once() -> None:
    """Перепроверка по сроку держит лида (`due_rows`: `FOR UPDATE SKIP LOCKED`) — очистка его
    гипотезы не ждёт её и не платит за него: проверяет второго, а исход первого пишет перепроверка."""
    held, free = "held@held-clean-race-sample.com", "free@free-clean-race-sample.com"
    async with committed_sessions() as made:
        hypothesis_id, held_id, free_id = await _two_leads(made, held, free)
        async with made() as recheck, made() as cleaner:
            await recheck.execute(
                update(SalesLeadModel)
                .where(SalesLeadModel.id == held_id)
                .values(verify_again_at=NOW - timedelta(minutes=5))
            )
            taken = (await recheck.execute(verify_again_jobs.due_rows(NOW))).tuples().all()
            assert [lead.id for lead, _run in taken] == [held_id]
            paid = Scripted()
            report = await asyncio.wait_for(
                cleaning.clean(cleaner, paid, hypothesis_id=hypothesis_id, now=NOW), MEETING
            )
            assert paid.asked == [free]
            assert report.checked == 1
            await recheck.execute(
                update(SalesLeadModel)
                .where(SalesLeadModel.id == held_id)
                .values(status=LeadStatus.READY, verification_status=VALID, verify_again_at=None)
            )
            await recheck.commit()
        assert await _row(made, held_id) == (LeadStatus.READY, VALID)
        assert await _row(made, free_id) == (LeadStatus.READY, VALID)


async def test_every_lead_of_the_batch_held_elsewhere_leaves_the_pass_with_nothing_to_pay() -> None:
    """Всю партию держит другая задача — проход кончается без проверок и без ошибки."""
    one, two = "one@one-clean-race-sample.com", "two@two-clean-race-sample.com"
    async with committed_sessions() as made:
        hypothesis_id, one_id, two_id = await _two_leads(made, one, two)
        async with made() as other, made() as cleaner:
            await other.execute(
                select(SalesLeadModel.id)
                .where(SalesLeadModel.id.in_([one_id, two_id]))
                .with_for_update()
            )
            paid = Scripted()
            report = await asyncio.wait_for(
                cleaning.clean(cleaner, paid, hypothesis_id=hypothesis_id, now=NOW), MEETING
            )
            await other.rollback()
        assert (paid.asked, report.checked) == ([], 0)
        assert await _row(made, one_id) == (LeadStatus.NEW, None)


async def test_a_lead_another_job_decided_after_the_pass_read_it_is_skipped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Проход прочёл лидов, а до его партии другая задача решила первого и закоммитила: под замком
    проход видит это и платит только за второго; вердикт другой задачи остаётся."""
    decided, free = "decided@decided-clean-race-sample.com", "free@free2-clean-race-sample.com"
    async with committed_sessions() as made:
        hypothesis_id, decided_id, free_id = await _two_leads(made, decided, free)
        read = cleaning._due_leads

        async def read_then_decided(
            session: AsyncSession, hypothesis: int | None, real: bool, moment: object
        ) -> list[SalesLeadModel]:
            found = await read(session, hypothesis, real, moment)  # type: ignore[arg-type]
            async with made() as other:
                await other.execute(
                    update(SalesLeadModel)
                    .where(SalesLeadModel.id == decided_id)
                    .values(status=LeadStatus.READY, verification_status=VALID)
                )
                await other.commit()
            return found

        monkeypatch.setattr(cleaning, "_due_leads", read_then_decided)
        async with made() as cleaner:
            paid = Scripted({decided: Verdict("invalid", 3, units=1)})
            await cleaning.clean(cleaner, paid, hypothesis_id=hypothesis_id, now=NOW)
        assert paid.asked == [free]
        assert await _row(made, decided_id) == (LeadStatus.READY, VALID)
        assert await _row(made, free_id) == (LeadStatus.READY, VALID)


async def test_a_lead_made_in_the_callers_transaction_is_cleaned(world: World) -> None:
    """Лид, которого вызывающий завёл и ещё не записал в базу (`session.add`), — свой: очистка его
    проверяет в той же транзакции, как до замка. Проверяльщик выдуманный: до замка он базу не
    спрашивает (месячный потолок — только у живого), и номер лиду даёт сам замок."""
    domain = await world.domain("own-clean-race-sample.com")
    lead = SalesLeadModel(
        hypothesis_id=world.hypothesis.id,
        domain_id=domain.id,
        email="own@own-clean-race-sample.com",
        source=LeadSource.IMPORT,
        status=LeadStatus.NEW,
    )
    world.session.add(lead)
    report = await cleaning.clean_leads(world.session, [lead], FixtureVerifier(), now=NOW)
    assert (report.checked, lead.status, lead.verification_status) == (
        1,
        LeadStatus.READY,
        "fixture:valid",
    )


async def test_a_ready_lead_cleaning_or_recheck_can_take_is_never_written_a_first_letter(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """«Готовые», которых возьмёт очистка (`verifier.due`) или перепроверка (`verify_again.due`), —
    только с неподтверждённым адресом: выдуманный вердикт при живом проверяльщике, `unknown` в свой
    день, «ещё проверяет» у такого лида. Сборка им не пишет и строку их не держит — значит, и замок
    очистки на время Hunter её не держит. «Готового» с проверенным адресом не берёт никто."""
    monkeypatch.setattr(sales_cfg, "VERIFIER_PROVIDER", verifier.LIVE)
    stale = NOW - timedelta(days=verifier.RECHECK_DAYS + 1)
    states = {
        "made-up@ready-race-sample.com": ("fixture:valid", NOW, None),
        "unknown-day@ready-race-sample.com": ("hunter:unknown", stale, None),
        "still-unknown@ready-race-sample.com": ("hunter:unknown", NOW, NOW - timedelta(minutes=1)),
        "still-made-up@ready-race-sample.com": ("fixture:valid", NOW, NOW - timedelta(minutes=1)),
        "valid@ready-race-sample.com": (VALID, stale, None),
        "accept-all@ready-race-sample.com": ("hunter:accept_all", stale, None),
    }
    for email, (status, verified_at, again_at) in states.items():
        lead = await world.lead(email, status=LeadStatus.READY)
        lead.verification_status, lead.verified_at, lead.verify_again_at = (
            status,
            verified_at,
            again_at,
        )
    await world.session.flush()
    taken = (
        await world.session.scalars(
            select(SalesLeadModel).where(
                SalesLeadModel.status == LeadStatus.READY,
                or_(verifier.due(True, NOW), verify_again.due(NOW)),
            )
        )
    ).all()
    assert {lead.email for lead in taken} == {
        "made-up@ready-race-sample.com",
        "unknown-day@ready-race-sample.com",
        "still-unknown@ready-race-sample.com",
        "still-made-up@ready-race-sample.com",
    }
    assert [lead.email for lead in taken if unconfirmed.first_letter(lead) is None] == []


def test_a_verdict_takes_the_recheck_date_off_the_lead() -> None:
    """Исход с вердиктом снимает срок и окно перепроверки: «готовый» с проверенным адресом в выборку
    перепроверки не попадает."""
    verdict = Verdict("valid", 97, units=1)
    row = cleaning._row(Outcome(1, LeadStatus.READY, verdict=verdict, verifier="hunter"), NOW)
    assert (row["verify_again_at"], row["verify_since"]) == (None, None)
