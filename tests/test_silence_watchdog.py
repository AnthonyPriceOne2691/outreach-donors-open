"""Сторож тишины: поломки, которые выглядят как «ничего не происходит».

Каждая тревога — это «при X не может быть Y». Тишина сама по себе
не поломка: писем не было — событий и не ждём. Поломка — тишина там,
где обязано быть шумно.
"""

from __future__ import annotations

import itertools
import logging
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from backend.api.settings import routes as settings_routes
from backend.config import serp as serp_cfg
from backend.features.ahrefs.client import AhrefsClient
from backend.features.core import usage
from backend.features.core.domain import (
    CrawlOutcome,
    MessageStatus,
    ReplyKind,
    RunStatus,
    Stage,
    StopReason,
)
from backend.features.core.models.crawl import CrawlRunModel
from backend.features.core.models.outreach import CampaignModel, MessageModel, ReplyModel
from backend.features.core.models.run import RunModel
from backend.features.donors.verdict import Thresholds
from backend.features.ops import silence as silence_module
from backend.features.ops.alarms import Alarm
from backend.features.ops.silence import alarms
from backend.features.ops.stage_silence import REPLY_SILENCE_DAYS
from backend.features.outreach.repository import EVERY_STAGE
from backend.features.runs.repository import RunRepository
from sqlalchemy.ext.asyncio import AsyncSession
from tests.conftest import make_donor
from tests.test_ahrefs_cap import known_key

NOW = datetime(2026, 9, 21, 12, 0, tzinfo=UTC)
#: Доставлено сутки назад — внутри окна тишины ответов (`stage_silence.REPLY_SILENCE_DAYS`).
_DAY_AGO = NOW - timedelta(days=1)
HOST = "donor.example.test"
T = Thresholds(min_dr=20, min_org_traffic=500, min_refdomains=100, min_keywords=300)


async def _campaign(session: AsyncSession) -> CampaignModel:
    campaign = CampaignModel(stage=Stage.DONORS, name="Проверка", status="running")
    session.add(campaign)
    await session.flush()
    return campaign


async def _letter(
    session: AsyncSession,
    *,
    status: MessageStatus,
    sent_at: datetime | None = None,
    next_action_at: datetime | None = None,
    provider_message_id: str | None = "sg-1",
    number: int = 0,
) -> MessageModel:
    domain = await make_donor(session, f"d{number}-{HOST}")
    campaign = await _campaign(session)
    message = MessageModel(
        campaign_id=campaign.id,
        domain_id=domain.id,
        step=0,
        status=status,
        subject="Hi",
        body="Hi",
        sent_at=sent_at,
        next_action_at=next_action_at,
        provider_message_id=provider_message_id,
        idempotency_key=f"donors:d{number}:0",
    )
    session.add(message)
    await session.flush()
    return message


def _codes(found: list) -> set[str]:
    return {alarm.code for alarm in found}


class TestQuietIsNotAlwaysBroken:
    async def test_empty_base_is_silent_for_a_reason(self, session: AsyncSession) -> None:
        assert await alarms(session, stages=EVERY_STAGE, now=NOW) == []

    async def test_fresh_letter_waits_without_alarm(self, session: AsyncSession) -> None:
        """Событие доставки идёт минутами — час ожидания не поломка."""
        await _letter(session, status=MessageStatus.SENT, sent_at=NOW - timedelta(hours=1))

        assert "delivery-silence:donors" not in _codes(
            await alarms(session, stages=EVERY_STAGE, now=NOW)
        )

    async def test_null_transport_does_not_raise_the_alarm(self, session: AsyncSession) -> None:
        """Нулевой транспорт событий не порождает: молчание при нём —
        его устройство, а не поломка."""
        await _letter(
            session,
            status=MessageStatus.SENT,
            sent_at=NOW - timedelta(days=2),
            provider_message_id="null-7",
        )

        assert "delivery-silence:donors" not in _codes(
            await alarms(session, stages=EVERY_STAGE, now=NOW)
        )


class TestOneLetterIsNotTheWebhook:
    """Висит одно письмо, а другие после него доставлены — вебхук жив: тревога говорит о письме
    и сервере получателя, а не велит проверять вебхук (29.10.2026)."""

    async def test_a_letter_waits_while_later_ones_are_delivered(
        self, session: AsyncSession
    ) -> None:
        stuck = await _letter(session, status=MessageStatus.SENT, sent_at=NOW - timedelta(hours=8))
        later = await _letter(
            session, status=MessageStatus.DELIVERED, sent_at=NOW - timedelta(hours=7), number=1
        )
        later.delivered_at = NOW - timedelta(hours=7)
        await session.flush()

        found = await alarms(session, stages=EVERY_STAGE, now=NOW)

        assert "delivery-silence:donors" not in _codes(found)
        pending = next(a for a in found if a.code == "delivery-pending:donors")
        assert pending.title == "Письма без исхода доставки — направление доноров"
        assert pending.detail.startswith(f"Письмо №{stuck.id} ушло больше 6 часов назад")
        assert "вебхук событий работает" in pending.detail

    async def test_deliveries_before_it_do_not_prove_the_webhook(
        self, session: AsyncSession
    ) -> None:
        """Доставки только до висящего письма не говорят, что вебхук жив и сейчас."""
        await _letter(session, status=MessageStatus.SENT, sent_at=NOW - timedelta(hours=8))
        earlier = await _letter(
            session, status=MessageStatus.DELIVERED, sent_at=NOW - timedelta(hours=12), number=1
        )
        earlier.delivered_at = NOW - timedelta(hours=11)
        await session.flush()

        found = await alarms(session, stages=EVERY_STAGE, now=NOW)

        assert "delivery-pending:donors" not in _codes(found)
        assert "вебхук" in next(a.detail for a in found if a.code == "delivery-silence:donors")

    async def test_a_deferral_proves_the_webhook(self, session: AsyncSession) -> None:
        """Отсрочка идёт тем же вебхуком: у письма, которое не принимают, других событий нет,
        а доставок у направления может не быть вовсе."""
        stuck = await _letter(session, status=MessageStatus.SENT, sent_at=NOW - timedelta(hours=8))
        stuck.deferred_at = NOW - timedelta(hours=7)
        await session.flush()

        found = await alarms(session, stages=EVERY_STAGE, now=NOW)

        assert "delivery-silence:donors" not in _codes(found)
        assert "вебхук событий работает" in next(
            a.detail for a in found if a.code == "delivery-pending:donors"
        )

    async def test_an_old_letter_does_not_hide_a_broken_webhook(
        self, session: AsyncSession
    ) -> None:
        """Застрявшее письмо, его отсрочка и доставка после него — всё до новых писем: новые
        молчат, значит вебхук сломался между ними, и тревога обязана сказать о нём (30.10.2026)."""
        old = await _letter(session, status=MessageStatus.SENT, sent_at=NOW - timedelta(hours=40))
        old.deferred_at = NOW - timedelta(hours=38)
        delivered = await _letter(
            session, status=MessageStatus.DELIVERED, sent_at=NOW - timedelta(hours=39), number=1
        )
        delivered.delivered_at = NOW - timedelta(hours=39)
        await _letter(
            session, status=MessageStatus.SENT, sent_at=NOW - timedelta(hours=8), number=2
        )
        await session.flush()

        found = await alarms(session, stages=EVERY_STAGE, now=NOW)

        assert "delivery-pending:donors" not in _codes(found)
        assert "вебхук" in next(a.detail for a in found if a.code == "delivery-silence:donors")

    async def test_many_letters_are_named_by_the_first_numbers(self, session: AsyncSession) -> None:
        stuck = [
            await _letter(
                session, status=MessageStatus.SENT, sent_at=NOW - timedelta(hours=12 - n), number=n
            )
            for n in range(5)
        ]
        found = await alarms(session, stages=EVERY_STAGE, now=NOW)

        silence = next(a for a in found if a.code == "delivery-silence:donors")
        first = ", ".join(f"№{letter.id}" for letter in stuck[:3])
        assert f"больше 6 часов: 5 ({first} и ещё 2)" in silence.detail


class TestSilenceThatMeansBroken:
    async def test_platform_says_nothing_about_delivery(self, session: AsyncSession) -> None:
        await _letter(session, status=MessageStatus.SENT, sent_at=NOW - timedelta(hours=8))

        found = await alarms(session, stages=EVERY_STAGE, now=NOW)

        assert "delivery-silence:donors" in _codes(found)
        assert "вебхук" in next(a.detail for a in found if a.code == "delivery-silence:donors")

    async def test_no_replies_at_all_on_a_delivered_batch(self, session: AsyncSession) -> None:
        for number in range(20):
            await _letter(session, status=MessageStatus.DELIVERED, number=number, sent_at=_DAY_AGO)

        assert "reply-silence:donors" in _codes(await alarms(session, stages=EVERY_STAGE, now=NOW))

    async def test_a_pause_in_sending_is_not_a_silence_of_replies(
        self, session: AsyncSession
    ) -> None:
        """Доставленные — за то же окно, что и ответы: пачка старше окна и пауза рассылки после
        неё тревоги не зажигают — раньше она горела бы до первого ответа (ревью продаж 13.10)."""
        before = NOW - timedelta(days=REPLY_SILENCE_DAYS, hours=1)
        for number in range(20):
            await _letter(session, status=MessageStatus.DELIVERED, number=number, sent_at=before)

        assert "reply-silence:donors" not in _codes(
            await alarms(session, stages=EVERY_STAGE, now=NOW)
        )

    async def test_one_recent_reply_is_enough_to_keep_quiet(self, session: AsyncSession) -> None:
        """Ответ на письмо доноров — их приём жив (ответ считается своим этапом рассылки)."""
        letters = [
            await _letter(session, status=MessageStatus.DELIVERED, number=number, sent_at=_DAY_AGO)
            for number in range(20)
        ]
        session.add(
            ReplyModel(
                kind=ReplyKind.HUMAN, from_email="a@b.c", raw_body="Hi", message_id=letters[0].id
            )
        )
        await session.flush()

        assert "reply-silence:donors" not in _codes(
            await alarms(session, stages=EVERY_STAGE, now=NOW)
        )

    async def test_followups_are_standing_still(self, session: AsyncSession) -> None:
        await _letter(
            session,
            status=MessageStatus.SENT,
            sent_at=NOW - timedelta(days=8),
            next_action_at=NOW - timedelta(hours=3),
        )

        assert "followups-stuck:donors" in _codes(
            await alarms(session, stages=EVERY_STAGE, now=NOW)
        )

    async def test_run_is_running_but_silent(self, session: AsyncSession) -> None:
        settings = await RunRepository(session).create_settings(
            T,
            geo_top_n=5,
            geo_min_share=0.2,
            metrics_ttl_days=90,
            price_ttl_days=150,
            units_cap=100_000,
        )
        run = RunModel(
            stage=Stage.DONORS,
            settings_id=settings.id,
            status=RunStatus.RUNNING,
            keywords=["a"],
            country="us",
        )
        session.add(run)
        await session.flush()
        run.updated_at = NOW - timedelta(hours=2)
        await session.flush()

        assert "runs-stuck" in _codes(await alarms(session, stages=EVERY_STAGE, now=NOW))

    async def test_cap_is_spent(self, session: AsyncSession) -> None:
        """Прогоны не идут не потому, что сломались, — деньги кончились.
        Выглядит это одинаково, поэтому названо словами. Кап — от ключа (снимок
        ответа Ahrefs), уровни до него — `tests/test_ahrefs_key.py`."""
        await known_key(session, key_limit=100_000)
        usage.record(session, operation="batch_metrics", units=100_000)
        await session.flush()

        found = await alarms(session, stages=EVERY_STAGE, now=NOW)

        assert "cap-reached" in _codes(found)


#: Номер сайта обхода: сайты в тестах разные, если тест не называет их сам (`hosts`).
_DONOR = itertools.count()


class TestCrawlBlocked:
    """Серия обходов, упёршихся в защиту: 30 % последних, а не один из десяти.

    Порог доли отказов в требовании — о страницах одного обхода: такой обход
    останавливает себя сам, и это видно в его отчёте. Тревога зовёт человека к серии.
    """

    @staticmethod
    async def _crawl(
        session: AsyncSession,
        *,
        outcome: CrawlOutcome = CrawlOutcome.OK,
        stop: StopReason = StopReason.EXHAUSTED,
        number: int = 1,
        hosts: tuple[str, ...] = (),
    ) -> None:
        """Обходы разных сайтов; `hosts` — обойти заново эти: счёт зависит от прошлого обхода."""
        for host in hosts or tuple(f"donor{next(_DONOR)}.example.test" for _ in range(number)):
            session.add(
                CrawlRunModel(
                    host=host,
                    outcome=outcome,
                    stop_reason=stop,
                    pages_opened=0 if outcome is CrawlOutcome.BLOCKED else 10,
                    articles=0,
                )
            )
        await session.flush()

    async def _blocked(self, session: AsyncSession) -> Alarm | None:
        """Тревога обхода — или `None`: серии нет."""
        found = await alarms(session, stages=EVERY_STAGE)
        return next((alarm for alarm in found if alarm.code == "crawl-blocked"), None)

    async def test_one_stopped_crawl_is_not_a_series(self, session: AsyncSession) -> None:
        """Останов виден в отчёте обхода; один из десяти — случай, а не повод звать человека."""
        await self._crawl(session, number=9)
        await self._crawl(session, outcome=CrawlOutcome.PARTIAL, stop=StopReason.UNHEALTHY)

        assert await self._blocked(session) is None

    async def test_two_of_ten_stay_quiet(self, session: AsyncSession) -> None:
        await self._crawl(session, number=8)
        await self._crawl(session, outcome=CrawlOutcome.PARTIAL, stop=StopReason.UNHEALTHY)
        await self._crawl(session, outcome=CrawlOutcome.BLOCKED, stop=StopReason.NO_START)

        assert await self._blocked(session) is None

    async def test_three_of_ten_raise_the_alarm(self, session: AsyncSession) -> None:
        await self._crawl(session, number=7)
        await self._crawl(
            session, outcome=CrawlOutcome.PARTIAL, stop=StopReason.UNHEALTHY, number=2
        )
        await self._crawl(session, outcome=CrawlOutcome.BLOCKED, stop=StopReason.NO_START)

        found = await self._blocked(session)

        assert found is not None
        assert "упёрлись в защиту 3: закрылись целиком 1, остановлены по доле отказов 2" in (
            found.detail
        )

    async def test_closed_and_stopped_at_once_counts_once(self, session: AsyncSession) -> None:
        """Обход и закрылся, и остановлен: один обход. Двойной счёт поднял бы тревогу на двух."""
        await self._crawl(session, number=8)
        await self._crawl(
            session, outcome=CrawlOutcome.BLOCKED, stop=StopReason.UNHEALTHY, number=2
        )

        assert await self._blocked(session) is None

    async def test_the_words_count_what_the_threshold_counts(self, session: AsyncSession) -> None:
        await self._crawl(session, number=7)
        await self._crawl(
            session, outcome=CrawlOutcome.BLOCKED, stop=StopReason.UNHEALTHY, number=3
        )

        found = await self._blocked(session)

        assert found is not None
        assert "упёрлись в защиту 3: закрылись целиком 3, остановлены по доле отказов 0" in (
            found.detail
        )

    async def test_only_the_last_ten_count(self, session: AsyncSession) -> None:
        """Старая серия ушла за окно — тревоги больше нет: она про то, что происходит сейчас."""
        await self._crawl(session, outcome=CrawlOutcome.BLOCKED, stop=StopReason.NO_START, number=5)
        await self._crawl(session, number=10)

        assert await self._blocked(session) is None

    async def test_a_lone_crawl_is_not_a_series(self, session: AsyncSession) -> None:
        """В свежей базе один обход — уже 100 %: доля без нижней границы звала бы человека."""
        await self._crawl(session, outcome=CrawlOutcome.BLOCKED, stop=StopReason.UNHEALTHY)

        assert await self._blocked(session) is None

    async def test_two_of_a_few_are_a_series(self, session: AsyncSession) -> None:
        """Обходов меньше десяти: два из трёх — серия и без полного окна."""
        await self._crawl(session, number=1)
        await self._crawl(
            session, outcome=CrawlOutcome.PARTIAL, stop=StopReason.UNHEALTHY, number=2
        )

        assert await self._blocked(session) is not None

    async def test_most_donors_closing_raises_it_too(self, session: AsyncSession) -> None:
        await self._crawl(session, outcome=CrawlOutcome.BLOCKED, stop=StopReason.NO_START, number=3)
        await self._crawl(session, number=1)

        codes = {alarm.code for alarm in await alarms(session, stages=EVERY_STAGE)}

        assert "crawl-blocked" in codes

    async def test_sites_closed_last_time_are_not_news(self, session: AsyncSession) -> None:
        """Ночной круг ставит таких последними: хвост круга не серия, сколько бы их там ни было."""
        closed = tuple(f"closed{index}.example.test" for index in range(5))
        await self._crawl(
            session, outcome=CrawlOutcome.BLOCKED, stop=StopReason.NO_START, hosts=closed
        )
        await self._crawl(session, number=10)
        await self._crawl(
            session, outcome=CrawlOutcome.PARTIAL, stop=StopReason.UNHEALTHY, hosts=closed
        )

        assert await self._blocked(session) is None

    async def test_a_site_that_opened_last_time_counts(self, session: AsyncSession) -> None:
        """Сайт открывался и упёрся: защита включилась сейчас, это и есть новость."""
        opened = tuple(f"opened{index}.example.test" for index in range(3))
        await self._crawl(session, hosts=opened)
        await self._crawl(session, number=7)
        await self._crawl(
            session, outcome=CrawlOutcome.BLOCKED, stop=StopReason.NO_START, hosts=opened
        )

        assert await self._blocked(session) is not None

    async def test_a_healthy_crawl_is_silent(self, session: AsyncSession) -> None:
        await self._crawl(session, number=5)

        codes = {alarm.code for alarm in await alarms(session, stages=EVERY_STAGE)}

        assert "crawl-blocked" not in codes

    async def test_no_crawls_at_all_is_not_an_alarm(self, session: AsyncSession) -> None:
        """Сторож говорит про то, что сломалось, а не про то,
        что ещё не начинали."""
        codes = {alarm.code for alarm in await alarms(session, stages=EVERY_STAGE)}

        assert "crawl-blocked" not in codes

    async def test_the_alarm_says_what_to_do(self, session: AsyncSession) -> None:
        """«Обход упирается» без продолжения — полсообщения."""
        await self._crawl(
            session, outcome=CrawlOutcome.BLOCKED, stop=StopReason.UNHEALTHY, number=2
        )

        found = await self._blocked(session)

        assert found is not None
        assert "каскада" in found.detail


class TestProvidersNotConfigured:
    """Ключей выдачи ещё нет — сервис уже на сервере. Это настройка,
    а не авария: ни пятисотки, ни трассировки каждые десять минут."""

    async def test_probe_names_it_instead_of_crashing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:

        class QuietAhrefs:
            async def limits_and_usage(self) -> None:
                return None

            async def aclose(self) -> None:
                return None

        monkeypatch.setattr(silence_module, "AhrefsClient", QuietAhrefs)
        monkeypatch.setattr(serp_cfg, "PROVIDER", "dataforseo")
        monkeypatch.setattr(serp_cfg, "LOGIN", "")

        first = await silence_module.probe_providers()
        alarm = await silence_module.probe_providers()

        assert first is None, "отказ, который сам не пройдёт, — тревога, когда повторился"
        assert alarm is not None
        assert "не настроен" in alarm.detail

    async def test_usage_screen_opens_without_serp_keys(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:

        class QuietAhrefs:
            async def aclose(self) -> None:
                return None

        monkeypatch.setattr(settings_routes, "AhrefsClient", QuietAhrefs)
        monkeypatch.setattr(serp_cfg, "PROVIDER", "dataforseo")
        monkeypatch.setattr(serp_cfg, "LOGIN", "")

        left, error = await settings_routes._serp_balance()

        assert left is None
        assert error is not None
        assert "не подключён" in error


class TestProviderAnswersWithAPage:
    """Ahrefs ответил 200 страницей вместо данных — посредник, заглушка на время
    работ. До 08.10.2026 `JSONDecodeError` уходил мимо `except AhrefsError` и ронял
    проход сторожа целиком — вместе с тревогами доноров."""

    @pytest.fixture(autouse=True)
    def _page_instead_of_data(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def page(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, text="<!doctype html><title>Maintenance</title>")

        def ahrefs() -> AhrefsClient:
            http = httpx.AsyncClient(
                transport=httpx.MockTransport(page), base_url="https://ahrefs.example.test"
            )
            return AhrefsClient(api_key="k", http=http)

        async def serp_answers() -> None:
            return None

        monkeypatch.setattr(silence_module, "AhrefsClient", ahrefs)
        monkeypatch.setattr(silence_module, "_serp_silent", serp_answers)

    async def test_probe_names_the_provider_instead_of_crashing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Страница вместо данных — сбой, который пройдёт сам: тревога — когда держится."""
        clock = [0.0]
        watch = silence_module.ProviderWatch(clock=lambda: clock[0])
        monkeypatch.setattr(silence_module, "WATCH", watch)

        [miss] = await silence_module.ask_providers()
        first = await silence_module.probe_providers()
        clock[0] = silence_module.PROVIDER_DOWN_MINUTES * 60
        alarm = await silence_module.probe_providers()

        assert (miss.name, miss.permanent) == ("Ahrefs", False)
        assert "не разобран как JSON" in miss.reason
        assert first is None
        assert alarm is not None
        assert (alarm.code, alarm.title) == ("provider-unreachable", "Провайдер не отвечает")
        assert alarm.detail.startswith("Не отвечает: Ahrefs — 15 мин подряд (")

    async def test_the_pass_keeps_the_other_alarms(
        self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await _letter(session, status=MessageStatus.SENT, sent_at=NOW - timedelta(hours=8))
        clock = [0.0]
        monkeypatch.setattr(
            silence_module, "WATCH", silence_module.ProviderWatch(clock=lambda: clock[0])
        )
        found = await alarms(session, stages=EVERY_STAGE, now=NOW)

        first = await silence_module.with_providers(found)
        clock[0] = silence_module.PROVIDER_DOWN_MINUTES * 60
        held = await silence_module.with_providers(found)

        assert _codes(first) >= {"delivery-silence:donors"}
        assert "provider-unreachable" not in _codes(first)
        assert {"provider-unreachable", "delivery-silence:donors"} <= _codes(held)


async def test_a_quiet_pass_says_so_in_the_journal(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Тревог нет и провайдеры отвечают — строка «тихо и правильно», а не молчание журнала."""

    async def everyone_answers() -> None:
        return None

    monkeypatch.setattr(silence_module, "probe_providers", everyone_answers)

    with caplog.at_level(logging.INFO, logger=silence_module.__name__):
        assert await silence_module.with_providers([]) == []

    assert "тихо и правильно" in caplog.text
