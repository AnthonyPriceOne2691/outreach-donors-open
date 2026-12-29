"""Повтор поиска адреса с пределом: правило очереди и запись исхода.

Поиск по базе записывал обрыв, таймаут, 5xx и 429 как «адреса нет», и донор,
недоступный в минуту сбоя, ждал повтора 180 дней. Решение Anthony 01.10.2026:
у такого прохода свой исход `no_answer` с причиной; повтор — следующий
прогон, через день, через неделю; четвёртый проход без ответа — `not_found`
на обычный срок. Правило одно на все очереди (`contacts/attempts.py`).

Здесь — расписание и запись на настоящей базе. Как лестница узнаёт, что
сайт не ответил, — `test_contacts_no_answer.py`.
"""

from __future__ import annotations

import importlib.util
import itertools
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from backend.config import contacts as cfg
from backend.features.contacts import attempts, mx
from backend.features.contacts.ladder import ContactLadder, LadderResult
from backend.features.contacts.provider import ProviderQuotaError
from backend.features.contacts.quality import Candidate
from backend.features.contacts.repository import ContactRepository, refusal_of
from backend.features.core.domain import ContactSource, ContactStatus
from backend.features.core.models.advertisers import AdvertiserModel
from backend.features.core.models.domain import DomainModel
from backend.features.core.models.donor import ContactModel, DonorModel
from backend.features.crawl.contacts import AdvertiserContactRepository
from sqlalchemy import Connection, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession
from tests.conftest import make_donor

NOW = datetime(2026, 10, 2, 12, 0, tzinfo=UTC)


def _silent(host: str) -> LadderResult:
    return LadderResult(host=host, status=ContactStatus.NO_ANSWER, reason="ошибка сервера: 503")


async def _state(session: AsyncSession, host: str) -> tuple[ContactStatus | None, int, str | None]:
    row = (
        await session.execute(
            select(DonorModel.contact_status, DonorModel.contact_tries, DonorModel.contact_reason)
            .join(DomainModel, DomainModel.id == DonorModel.domain_id)
            .where(DomainModel.host == host)
        )
    ).one()
    return row.contact_status, row.contact_tries, row.contact_reason


class TestTheSchedule:
    async def test_three_retries_then_not_found(self, session: AsyncSession) -> None:
        """Следующий прогон, через день, через неделю — и «адреса нет»."""
        await make_donor(session, "site-sample.com")
        queue = ContactRepository(session)
        moment = NOW
        for tries, wait in enumerate(attempts.RETRY_DELAYS, start=1):
            await queue.save([_silent("site-sample.com")], now=moment)
            assert await _state(session, "site-sample.com") == (
                ContactStatus.NO_ANSWER,
                tries,
                "ошибка сервера: 503",
            )
            if wait:
                early = moment + wait - timedelta(minutes=1)
                assert await queue.pending_hosts(now=early) == [], f"после {tries}-й рано"
            moment += wait
            assert await queue.pending_hosts(now=moment) == ["site-sample.com"], (
                f"после {tries}-й пора"
            )
            assert (await queue.last_tries(["site-sample.com"])) == (
                {"site-sample.com"} if tries == attempts.MAX_RETRIES else set()
            )

        await queue.save([_silent("site-sample.com")], now=moment)
        status, tries, reason = await _state(session, "site-sample.com")
        assert (status, tries) == (ContactStatus.NOT_FOUND, 0)
        assert reason == "сдались после 4 проходов без ответа: ошибка сервера: 503"
        assert await queue.pending_hosts(now=moment + timedelta(days=30)) == []

    @pytest.mark.parametrize("found", [True, False], ids=["found", "empty"])
    async def test_last_try_survives_quota_refusal(
        self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, found: bool
    ) -> None:
        """После исчерпания квоты последняя попытка всё ещё зовёт платный поиск."""
        host = "site-sample.com"
        email = f"editor@{host}"
        domain = await make_donor(session, host)
        queue = ContactRepository(session)
        moment = NOW
        for delay in attempts.RETRY_DELAYS:
            await queue.save([_silent(host)], now=moment)
            moment += delay

        monkeypatch.setattr(
            "backend.features.contacts.ladder.mail_route", AsyncMock(return_value=mx.MailRoute.MX)
        )
        paid = Mock(name="paid")
        paid.name = "stub"
        answers = [Candidate(email, ContactSource.PROVIDER, confidence=90)] if found else []
        paid.find_emails = AsyncMock(side_effect=[ProviderQuotaError("квота исчерпана"), answers])

        def silent_site(request: httpx.Request) -> httpx.Response:
            return httpx.Response(503, request=request)

        async def run_pass(at: datetime) -> None:
            assert await queue.pending_hosts(now=at) == [host]
            last = await queue.last_tries([host])
            async with httpx.AsyncClient(transport=httpx.MockTransport(silent_site)) as http:
                ladder = ContactLadder(http, provider=paid, silence=lambda: "ошибка сервера: 503")
                result = await ladder.find(host, last_try=host in last)
            await queue.save([result], now=at)

        await run_pass(moment)
        paid.find_emails.assert_awaited_once_with(host)
        status, tries, _ = await _state(session, host)
        assert (status, tries) == (ContactStatus.NO_QUOTA, attempts.MAX_RETRIES)
        retry = moment + timedelta(days=1)
        assert await queue.pending_hosts(now=retry - timedelta(seconds=1)) == []

        paid.find_emails.reset_mock()
        await run_pass(retry)
        paid.find_emails.assert_awaited_once_with(host)
        status, tries, _ = await _state(session, host)
        assert tries == 0
        saved = await session.scalars(
            select(ContactModel.email).where(ContactModel.domain_id == domain.id)
        )
        assert list(saved) == ([email] if found else [])
        if found:
            assert status is ContactStatus.FOUND
        else:
            assert status is ContactStatus.NOT_FOUND
            expiry = retry + timedelta(days=cfg.CONTACT_TTL_DAYS)
            assert await queue.pending_hosts(now=expiry - timedelta(seconds=1)) == []
            assert await queue.pending_hosts(now=expiry + timedelta(seconds=1)) == [host]

    async def test_an_answer_resets_the_count(self, session: AsyncSession) -> None:
        await make_donor(session, "site-sample.com")
        queue = ContactRepository(session)
        await queue.save([_silent("site-sample.com")], now=NOW)
        await queue.save([_silent("site-sample.com")], now=NOW)
        await queue.save(
            [LadderResult(host="site-sample.com", status=ContactStatus.NOT_FOUND)], now=NOW
        )
        assert await _state(session, "site-sample.com") == (ContactStatus.NOT_FOUND, 0, None)

    async def test_quota_does_not_touch_the_count(self, session: AsyncSession) -> None:
        """Квота — «не спросили»: счёт молчания сайта она не сбрасывает."""
        await make_donor(session, "site-sample.com")
        queue = ContactRepository(session)
        await queue.save([_silent("site-sample.com")], now=NOW)
        await queue.save(
            [LadderResult(host="site-sample.com", status=ContactStatus.NO_QUOTA)], now=NOW
        )
        assert await _state(session, "site-sample.com") == (
            ContactStatus.NO_QUOTA,
            1,
            "ошибка сервера: 503",
        )

    async def test_words_agree_with_the_query(self, session: AsyncSession) -> None:
        """Экран говорит «повторится не раньше …» ровно тогда, когда запрос
        донора не берёт, — на каждом шаге расписания и на его границах."""
        steps = [timedelta(0), timedelta(hours=23), timedelta(days=1), timedelta(days=6)]
        steps += [timedelta(days=7), timedelta(days=200)]
        disagreements: list[str] = []
        for index, (tries, ago) in enumerate(itertools.product(range(5), steps)):
            domain = await make_donor(session, f"state-{index}.example.test")
            await session.execute(
                update(DonorModel)
                .where(DonorModel.domain_id == domain.id)
                .values(
                    contact_status=ContactStatus.NO_ANSWER,
                    contact_tries=tries,
                    contact_attempted_at=NOW - ago,
                    contact_reason="нет ответа: обрыв или таймаут",
                )
            )
            donor = (
                await session.execute(select(DonorModel).where(DonorModel.domain_id == domain.id))
            ).scalar_one()
            await session.refresh(donor)
            waits = await ContactRepository(session, donor_id=donor.id).pending_count(now=NOW)
            said = refusal_of(donor, now=NOW)
            if bool(waits) != (said is None):
                disagreements.append(f"{tries} раз, {ago} назад: запрос {waits}, слова {said!r}")
        assert disagreements == []

    async def test_advertisers_follow_the_same_rule(self, session: AsyncSession) -> None:
        """Правило одно на все очереди: рекламодатель повторяется так же."""
        domain = DomainModel(host="site-sample.com")
        session.add(domain)
        await session.flush()
        session.add(AdvertiserModel(domain_id=domain.id))
        await session.flush()
        queue = AdvertiserContactRepository(session)

        await queue.save([_silent("site-sample.com")], now=NOW)
        await queue.save([_silent("site-sample.com")], now=NOW)
        assert await queue.pending_hosts(now=NOW + timedelta(hours=23)) == []
        assert await queue.pending_hosts(now=NOW + timedelta(days=1)) == ["site-sample.com"]


MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "backend/migrations/versions/b3e8d1f04a62_contact_no_answer.py"
)


def _migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("contact_no_answer_migration", MIGRATION)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _columns(connection: Connection) -> set[tuple[str, str]]:
    rows = connection.execute(
        text(
            "SELECT table_name, column_name FROM information_schema.columns "
            "WHERE column_name IN ('contact_tries', 'contact_reason')"
        )
    )
    return {(table, column) for table, column in rows.tuples()}


def _down_and_up(connection: Connection) -> tuple[set[tuple[str, str]], set[tuple[str, str]]]:
    """Откат и подъём миграции на соединении теста — в его транзакции."""
    migration = _migration()
    with Operations.context(MigrationContext.configure(connection)):
        migration.downgrade()
        after_downgrade = _columns(connection)
        migration.upgrade()
    return after_downgrade, _columns(connection)


class TestTheMigration:
    async def test_down_and_up_again(self, session: AsyncSession) -> None:
        """Откат снимает счёт и причину у обеих очередей, подъём возвращает.

        Значение `no_answer` откат оставляет: из перечисления Postgres его
        не убрать без пересоздания типа (см. докстринг отката).
        """
        connection = await session.connection()
        after_downgrade, after_upgrade = await connection.run_sync(_down_and_up)
        expected = {
            (table, column)
            for table in ("donors", "advertisers")
            for column in ("contact_tries", "contact_reason")
        }
        assert after_downgrade.isdisjoint(expected)
        assert expected <= after_upgrade
        labels = await session.scalars(text("SELECT unnest(enum_range(NULL::contactstatus))::text"))
        assert "no_answer" in set(labels)
