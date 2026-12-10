"""Прогноз рассылки по HTTP (`GET /api/letters/forecast`) — экран «Рассылка».

Кто пускается — как у очереди писем: смотреть может каждый с доступом к базе, этап продаж — ещё с
правом «Продажи» (П2): без него 403 словами, а прогноз доноров открыт. Что видно — на базе: доноры
без окна получателя (пишут каждый день, вручную — срок без часов), продажи с подставным модулем
продаж (окно пн–пт, автоотправка с паузой, запас сборки и пояса очереди — ответы моста). Часы
прогноза стоят на выдуманной среде; ящики, домены и адреса — выдуманные.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from typing import Any

import pytest
from backend.config import outreach as outreach_cfg
from backend.features.core import stage_forecast, stages
from backend.features.core.domain import MessageStatus, SenderStatus, Stage, UserRole
from backend.features.core.models.access import UserModel
from backend.features.core.models.domain import DomainModel
from backend.features.core.models.outreach import (
    CampaignModel,
    MessageModel,
    SenderModel,
    SendingDomainModel,
)
from backend.features.core.stages import MailPolicy
from backend.features.core.window import Pace, SendWindow
from backend.features.letters import forecast as forecast_module
from backend.features.outreach import capacity
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession
from tests.conftest import bearer
from tests.test_sales_stage_bridge import FakeSalesMail, unregistered

MakeUser = Callable[..., Awaitable[UserModel]]
SignIn = Callable[..., Awaitable[str]]

#: Среда, 10:00 UTC: окно в Берлине (летнее время) — 07:00–15:00 UTC.
NOW = datetime(2026, 10, 21, 10, 0, tzinfo=UTC)
TODAY = NOW.date()
URL = "/api/letters/forecast"
#: Почему письмо очереди не уйдёт, пока его не поправят, — выдуманными словами подставного модуля.
HELD = "выдуманная причина: адрес лида ждёт проверки"

__all__ = ["unregistered"]  # подставной модуль продаж — фикстурой соседнего набора


class _Frozen(datetime):
    """Часы прогноза на выдуманной среде: дни недели и разгон в ответе не плывут."""

    @classmethod
    def now(cls, tz: tzinfo | None = None) -> datetime:  # type: ignore[override]
        return NOW if tz is not None else NOW.replace(tzinfo=None)


@pytest.fixture(autouse=True)
def _frozen(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(forecast_module, "datetime", _Frozen)


def _clock_at(moment: datetime) -> type[datetime]:
    """Часы прогноза на другой минуте — вечер после закрытия окна, суббота."""

    class _Clock(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> datetime:  # type: ignore[override]
            return moment if tz is not None else moment.replace(tzinfo=None)

    return _Clock


@dataclass
class ForecastSales(FakeSalesMail):
    """Подставной модуль продаж, который отвечает и прогнозу (`stage_forecast.SalesForecast`)."""

    extra: int = 40
    queued_in: Mapping[str | None, int] | None = None
    stuck_in: Mapping[str, int] | None = None
    stopped: str | None = None

    async def supply(self, _session: AsyncSession) -> int:
        self.asked.append("supply")
        return self.extra

    async def queue_zones(self, _session: AsyncSession) -> Mapping[str | None, int]:
        self.asked.append("queue_zones")
        return self.queued_in or {}

    async def queue_stuck(self, _session: AsyncSession) -> Mapping[str, int]:
        self.asked.append("queue_stuck")
        return self.stuck_in or {}

    async def autosend_stop(self, _session: AsyncSession, _now: datetime) -> str | None:
        self.asked.append("autosend_stop")
        return self.stopped


@pytest.fixture
def sales_module(unregistered: None, monkeypatch: pytest.MonkeyPatch) -> ForecastSales:
    """Продажи подключены подставным модулем — и к почте, и к прогнозу (`register_forecast`): окно
    пн–пт 09–17, автоотправка с паузой 15 минут."""
    found = ForecastSales(
        rules=MailPolicy(
            window=SendWindow(days=frozenset(range(5)), start=time(9), end=time(17)),
            pace=Pace(gap=timedelta(minutes=15), spread=0.5),
        ),
        queued_in={"Europe/Berlin": 3, "America/New_York": 1, None: 2},
        stuck_in={HELD: 1},
    )
    stages.register_sales(lambda: found)
    monkeypatch.setattr(stage_forecast._ANSWERS, "load", lambda: found)
    return found


async def _box(
    session: AsyncSession, email: str, stage: Stage, *, wrote: int | None = 40, enabled: bool = True
) -> SenderModel:
    """Ящик этапа: `wrote` — сколько дней назад ушло первое письмо разгона."""
    box = SenderModel(
        domain=email.split("@", 1)[1],
        email=email,
        stage=stage,
        daily_cap=20,
        status=SenderStatus.FREE,
        enabled=enabled,
        warmup_started_at=NOW - timedelta(days=100),
        warmup_first_sent_at=None if wrote is None else NOW - timedelta(days=wrote),
    )
    session.add(box)
    await session.flush()
    return box


@dataclass
class _Letters:
    """Письма рассылки этапа на выдуманных доменах."""

    session: AsyncSession
    campaign: CampaignModel
    made: int = 0

    async def add(self, **fields: Any) -> MessageModel:
        self.made += 1
        domain = DomainModel(host=f"site-{self.campaign.stage.value}-{self.made}.example.test")
        self.session.add(domain)
        await self.session.flush()
        letter = MessageModel(
            campaign_id=self.campaign.id,
            domain_id=domain.id,
            contact_id=None,
            idempotency_key=f"forecast:{self.campaign.stage.value}:{self.made}",
            subject="A made-up subject",
            body="A made-up body.",
            **{"step": 0, "status": MessageStatus.QUEUED, **fields},
        )
        self.session.add(letter)
        await self.session.flush()
        return letter


async def _letters(session: AsyncSession, stage: Stage) -> _Letters:
    campaign = CampaignModel(name=f"Прогноз {stage.value}", stage=stage, status="draft")
    session.add(campaign)
    await session.flush()
    return _Letters(session, campaign)


@pytest.fixture
async def donors(session: AsyncSession) -> SenderModel:
    """Доноры: ящик с законченным разгоном, ящик на втором дне разгона и выключенный; 30 писем в
    очереди, две добивки в сроке, ушедшие письма вчера, позавчера и сегодня."""
    finished = await _box(session, "outreach1@mail-d.example.test", Stage.DONORS)
    young = await _box(session, "outreach2@mail-e.example.test", Stage.DONORS, wrote=1)
    await _box(session, "outreach3@mail-e.example.test", Stage.DONORS, enabled=False)
    letters = await _letters(session, Stage.DONORS)
    for _ in range(30):
        await letters.add()
    sent = MessageStatus.SENT
    await letters.add(
        status=sent, sent_at=NOW - timedelta(days=9), next_action_at=NOW - timedelta(days=2)
    )
    await letters.add(
        status=sent, sent_at=NOW - timedelta(days=9), next_action_at=NOW + timedelta(days=1)
    )
    # Ответ погасил срок — добивки нет; отказ доставки и последний шаг цепочки — тоже не в счёт.
    await letters.add(status=sent, sent_at=NOW - timedelta(days=9), next_action_at=None)
    await letters.add(
        status=MessageStatus.BOUNCED, sent_at=NOW - timedelta(days=9), next_action_at=NOW
    )
    await letters.add(step=2, status=sent, sent_at=NOW - timedelta(days=9), next_action_at=NOW)
    for _ in range(3):
        await letters.add(status=sent, sent_at=NOW - timedelta(days=2), sender_id=finished.id)
    await letters.add(step=1, status=sent, sent_at=NOW - timedelta(days=1), sender_id=finished.id)
    for _ in range(2):
        await letters.add(status=sent, sent_at=NOW - timedelta(hours=1), sender_id=finished.id)
    await session.commit()
    return young


@pytest.fixture
async def viewer(make_user: MakeUser, sign_in: SignIn) -> dict[str, str]:
    """Оператор: смотреть может, право «Продажи» у него в роли."""
    await make_user("viewer@team.example.com", role=UserRole.OPERATOR)
    return bearer(await sign_in("viewer@team.example.com"))


@pytest.fixture
async def outsider(make_user: MakeUser, sign_in: SignIn) -> dict[str, str]:
    """Оператор, у которого право «Продажи» снято поимённо."""
    await make_user("outsider@team.example.com", permissions={"sales": False})
    return bearer(await sign_in("outsider@team.example.com"))


# --- кто пускается --------------------------------------------------------------------------


async def test_without_a_pass_nobody_sees_the_forecast(client: AsyncClient) -> None:
    response = await client.get(URL)

    assert response.status_code == 403


async def test_without_the_sales_right_the_sales_forecast_is_refused_in_words(
    client: AsyncClient, outsider: dict[str, str], unregistered: None
) -> None:
    """Очередь и ящики продаж — данные этапа (П2): без права «Продажи» — 403 словами, а прогноз
    доноров открыт, как и их очередь."""
    refused = await client.get(URL, params={"stage": "sales"}, headers=outsider)
    donors = await client.get(URL, params={"stage": "donors"}, headers=outsider)

    assert refused.status_code == 403, refused.text
    assert refused.json()["detail"] == "Письма продаж — только с правом «Продажи»"
    assert donors.status_code == 200, donors.text


@pytest.mark.parametrize(
    ("params", "said"),
    [({"days": 32}, "31"), ({"days": 0}, "1"), ({"back": 32}, "31"), ({"back": -1}, "0")],
)
async def test_days_are_bounded_by_a_month(
    client: AsyncClient, viewer: dict[str, str], params: dict[str, int], said: str
) -> None:
    response = await client.get(URL, params=params, headers=viewer)

    assert response.status_code == 422, response.text
    assert said in response.text


# --- доноры: окна нет, вручную -------------------------------------------------------------


async def test_donors_write_every_day_and_their_queue_date_has_no_hours(
    client: AsyncClient, viewer: dict[str, str], donors: SenderModel
) -> None:
    response = await client.get(URL, params={"days": 3, "back": 2}, headers=viewer)

    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["stage"], body["queued_first"], body["supply_extra"]) == ("donors", 30, None)
    assert body["queued_stuck"] is None
    assert (body["window"], body["zone"], body["pace"], body["blocked"]) == (None, None, None, None)
    assert body["today"] == {
        "sent_first": 2,
        "sent_followups": 0,
        "allowance": 25,
        "remaining_first": 23,
        "cut": None,
    }
    days = [
        (
            day["day"],
            day["sending_day"],
            day["capacity_first"],
            day["planned_first"],
            day["followups_due"],
        )
        for day in body["days"]
    ]
    assert days == [
        ("2026-10-21", True, 25, 23, 1),
        ("2026-10-22", True, 30, 7, 1),
        ("2026-10-23", True, 30, 0, 0),
    ]
    # Два ушедших и остаток 23 — мощность дня целиком: причины нет (12.11.2026:
    # строка «сегодня уже ушло … — остаток дня …» читалась причиной у дня без помех).
    assert body["days"][0]["why_not"] is None
    assert body["past"] == [
        {"day": "2026-10-19", "sent_first": 3, "sent_followups": 0},
        {"day": "2026-10-20", "sent_first": 0, "sent_followups": 1},
    ]
    eta = body["queue_eta"]
    assert (eta["day"], eta["sending_days"], eta["hours"]) == ("2026-10-22", 2, None)
    assert "вручную: пачка выбирает дневной лимит за секунды" in eta["words"]


async def test_today_names_what_the_filter_refused_without_what_has_gone(
    client: AsyncClient, session: AsyncSession, viewer: dict[str, str], donors: SenderModel
) -> None:
    """Сегодня у доноров ушло два первых письма, а лимит их домена — четыре письма — выбрал ящик
    рекламодателей на нём же: ящик доноров на этом домене сегодня больше не пишет, и день не
    выберет мощность. Причина — слова фильтра; слов «сегодня уже ушло…» перед ними нет."""
    session.add(SendingDomainModel(domain="mail-d.example.test", stage=Stage.DONORS, daily_limit=4))
    neighbour = await _box(session, "offers@mail-d.example.test", Stage.ADVERTISERS)
    letters = await _letters(session, Stage.ADVERTISERS)
    for _ in range(4):
        await letters.add(
            status=MessageStatus.SENT, sent_at=NOW - timedelta(hours=2), sender_id=neighbour.id
        )
    await session.commit()

    body = (await client.get(URL, params={"days": 1, "back": 0}, headers=viewer)).json()

    today = body["days"][0]
    assert (body["today"]["sent_first"], today["capacity_first"], today["planned_first"]) == (
        2,
        9,
        5,
    )
    assert today["why_not"] == "домен исчерпан на сегодня: mail-d.example.test — 6 из 4"


async def test_a_mailbox_stopped_after_its_letters_stays_in_the_capacity_of_the_day(
    client: AsyncClient, session: AsyncSession, viewer: dict[str, str]
) -> None:
    """Ящик выключили днём, уже после трёх писем: мощность сегодняшнего дня считает их — «ушло и
    ещё уйдёт» равно мощности, и причины у дня нет. `today.allowance` и мощность первой строки
    плана — одно число. До 12.11.2026 мощность была двадцать при двадцати трёх «ушло и ещё уйдёт».
    Завтра выключенный ящик не пишет: мощность — только включённого."""
    await _box(session, "outreach1@mail-d.example.test", Stage.DONORS)
    stopped = await _box(session, "outreach2@mail-e.example.test", Stage.DONORS, enabled=False)
    letters = await _letters(session, Stage.DONORS)
    for _ in range(30):
        await letters.add()
    for _ in range(3):
        await letters.add(
            status=MessageStatus.SENT, sent_at=NOW - timedelta(hours=2), sender_id=stopped.id
        )
    await session.commit()

    body = (await client.get(URL, params={"days": 2, "back": 0}, headers=viewer)).json()

    assert body["today"] == {
        "sent_first": 3,
        "sent_followups": 0,
        "allowance": 23,
        "remaining_first": 20,
        "cut": None,
    }
    today, tomorrow = body["days"]
    assert (today["capacity_first"], today["planned_first"], today["why_not"]) == (23, 20, None)
    assert today["capacity_first"] == body["today"]["allowance"]
    assert (tomorrow["capacity_first"], tomorrow["planned_first"]) == (20, 10)


async def test_followups_over_a_box_daily_cap_are_planned_for_the_next_days(
    session: AsyncSession,
    client: AsyncClient,
    viewer: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Суточный потолок добивок ящика (`OUTREACH_FOLLOWUP_PER_SENDER_PER_DAY`) — и в плане: ящик,
    у которого подошло пять добивок, а одна сегодня уже ушла, отдаст сегодня ещё одну и по две в
    следующие дни; сосед со своей одной добивкой от него не зависит. Без этого план обещал бы
    сегодня все шесть."""
    monkeypatch.setattr(outreach_cfg, "FOLLOWUP_PER_SENDER_PER_DAY", 2)
    busy = await _box(session, "outreach1@mail-d.example.test", Stage.DONORS)
    calm = await _box(session, "outreach2@mail-e.example.test", Stage.DONORS)
    letters = await _letters(session, Stage.DONORS)
    sent, long_ago = MessageStatus.SENT, NOW - timedelta(days=9)
    for _ in range(5):
        await letters.add(status=sent, sent_at=long_ago, next_action_at=NOW, sender_id=busy.id)
    await letters.add(status=sent, sent_at=long_ago, next_action_at=NOW, sender_id=calm.id)
    # Добивка, ушедшая с занятого ящика час назад: место в сегодняшнем потолке занято.
    await letters.add(step=1, status=sent, sent_at=NOW - timedelta(hours=1), sender_id=busy.id)
    await session.commit()

    response = await client.get(URL, params={"days": 4, "back": 0}, headers=viewer)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["today"]["sent_followups"] == 1
    assert [day["followups_due"] for day in body["days"]] == [1 + 1, 2, 2, 0]


async def test_donor_followups_due_on_the_weekend_are_planned_for_monday(
    session: AsyncSession, client: AsyncClient, viewer: dict[str, str]
) -> None:
    """Добивка донору ждёт его рабочих дней (16.11.2026): «Добивок: план» в субботу и воскресенье —
    ноль, их сроки — в понедельнике. Первые письма руками уходят и в выходные: день отправки у
    субботы остаётся."""
    box = await _box(session, "outreach1@mail-d.example.test", Stage.DONORS)
    letters = await _letters(session, Stage.DONORS)
    saturday = datetime(2026, 10, 24, 12, 0, tzinfo=UTC)
    for due in (saturday, saturday, saturday + timedelta(days=1)):
        await letters.add(
            status=MessageStatus.SENT,
            sent_at=NOW - timedelta(days=9),
            next_action_at=due,
            sender_id=box.id,
        )
    await session.commit()

    response = await client.get(URL, params={"days": 7, "back": 0}, headers=viewer)

    assert response.status_code == 200, response.text
    days = [(d["day"], d["sending_day"], d["followups_due"]) for d in response.json()["days"]]
    assert days[3:6] == [("2026-10-24", True, 0), ("2026-10-25", True, 0), ("2026-10-26", True, 3)]
    assert sum(day for _, _, day in days) == 3


async def test_donor_mailboxes_show_their_warmup_and_the_next_step(
    client: AsyncClient, viewer: dict[str, str], donors: SenderModel
) -> None:
    """Новые ящики видны сами; у ящика на втором дне разгона — завтрашняя ступень 10."""
    response = await client.get(URL, headers=viewer)

    senders = {box["email"]: box for box in response.json()["senders"]}
    assert set(senders) == {
        "outreach1@mail-d.example.test",
        "outreach2@mail-e.example.test",
        "outreach3@mail-e.example.test",
    }
    young = senders["outreach2@mail-e.example.test"]
    assert (young["warmup_day"], young["allowance_today"], young["sent_today"]) == (2, 5, 0)
    assert (young["next_step_on"], young["next_step_allowance"]) == ("2026-10-22", 10)
    finished = senders["outreach1@mail-d.example.test"]
    assert (finished["warmup_finished"], finished["next_step_on"], finished["sent_today"]) == (
        True,
        None,
        2,
    )
    assert senders["outreach3@mail-e.example.test"]["enabled"] is False


async def test_a_refused_mailbox_is_named_shortly_and_in_full_words(
    client: AsyncClient, session: AsyncSession, viewer: dict[str, str], donors: SenderModel
) -> None:
    """Домен ящика на паузе: строка ящика на экране доменов говорит коротко — значком, слова фильтра
    целиком — по нажатию (`limits.short`). У ящика, который берёт письма, нет ни того, ни другого."""
    paused = {"paused_at": NOW, "pause_reason": "выдуманная жалоба"}
    session.add(
        SendingDomainModel(
            domain="mail-d.example.test", stage=Stage.DONORS, daily_limit=30, **paused
        )
    )
    await session.commit()

    body = (await client.get(URL, headers=viewer)).json()

    senders = {box["email"]: box for box in body["senders"]}
    assert (
        senders["outreach1@mail-d.example.test"]["refused_short"],
        senders["outreach1@mail-d.example.test"]["refused"],
    ) == ("домен на паузе", "домен на паузе: mail-d.example.test — выдуманная жалоба")
    young = senders[donors.email]
    assert (young["refused_short"], young["refused"]) == (None, None)


async def test_a_new_mailbox_warms_up_from_the_first_sending_day(
    client: AsyncClient, session: AsyncSession, viewer: dict[str, str]
) -> None:
    """Ящик заведён, а первого письма ещё нет: прогноз предполагает его сегодня (у доноров окна
    нет), и мощность растёт ступенями разгона, а следующая ступень названа днём."""
    await _box(session, "fresh@mail-n.example.test", Stage.DONORS, wrote=None)
    letters = await _letters(session, Stage.DONORS)
    await letters.add()
    await session.commit()

    body = (await client.get(URL, params={"days": 5}, headers=viewer)).json()

    assert [day["capacity_first"] for day in body["days"]] == [5, 5, 10, 10, 15]
    [fresh] = body["senders"]
    assert (fresh["first_letter_at"], fresh["warmup_day"], fresh["allowance_today"]) == (None, 1, 5)
    assert (fresh["next_step_on"], fresh["next_step_allowance"]) == ("2026-10-23", 10)


async def test_a_disabled_mailbox_has_no_next_step(
    client: AsyncClient, session: AsyncSession, viewer: dict[str, str]
) -> None:
    """Выключенный ящик не пишет: следующей ступени разгона у него нет — ни у ещё не писавшего,
    ни у того, чей разгон идёт. На стенде 26.10.2026 выключенный ящик показывал «ср 28.10 — до 10
    в день» рядом со словом «выключен»: разгон нового ящика предполагался и ему."""
    await _box(session, "fresh@mail-n.example.test", Stage.DONORS, wrote=None, enabled=False)
    await _box(session, "young@mail-n.example.test", Stage.DONORS, wrote=1, enabled=False)
    letters = await _letters(session, Stage.DONORS)
    await letters.add()
    await session.commit()

    body = (await client.get(URL, params={"days": 5}, headers=viewer)).json()

    assert [
        (box["enabled"], box["next_step_on"], box["next_step_allowance"]) for box in body["senders"]
    ] == [
        (False, None, None),
        (False, None, None),
    ]


# --- продажи: окно, автоотправка и ответы моста --------------------------------------------


async def test_sales_follow_the_recipient_window_and_the_autosend_pace(
    client: AsyncClient, session: AsyncSession, viewer: dict[str, str], sales_module: ForecastSales
) -> None:
    """Четыре письма в очереди (одно не уйдёт, пока адрес не проверят) и сорок у сборки, один ящик по
    двадцать: очередь уходит сегодня — три паузы по 15 минут от сейчас; в пятницу кончается запас, в
    выходные окна нет."""
    await _box(session, "sales1@mail-s.example.test", Stage.SALES)
    letters = await _letters(session, Stage.SALES)
    for _ in range(4):
        await letters.add()
    await session.commit()

    response = await client.get(URL, params={"stage": "sales"}, headers=viewer)

    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["queued_first"], body["supply_extra"]) == (4, 40)
    assert body["queued_stuck"] == {"letters": 1, "reasons": [{"words": HELD, "letters": 1}]}
    assert (body["window"], body["zone"]) == ("пн–пт 09:00–17:00", "Europe/Berlin")
    assert body["pace"] == {"gap_minutes": 15, "spread": 0.5}
    assert [(day["capacity_first"], day["planned_first"]) for day in body["days"]] == [
        (20, 20),
        (20, 20),
        (20, 3),
        (0, 0),
        (0, 0),
        (20, 0),
        (20, 0),
    ]
    saturday = body["days"][3]
    assert (saturday["sending_day"], saturday["why_not"]) == (
        False,
        "не день отправки: окно получателя — пн–пт 09:00–17:00 по его часам",
    )
    eta = body["queue_eta"]
    assert (eta["day"], eta["sending_days"], eta["hours"]) == ("2026-10-21", 1, 0.8)
    assert body["paused"] is None
    assert {"supply", "queue_zones", "queue_stuck", "autosend_stop"} <= set(sales_module.asked)


@pytest.mark.parametrize(
    ("moment", "whole", "why"),
    [
        # Среда, 16:00 UTC: окно в Берлине закрылось в 15:00 — день отправки был.
        (
            NOW.replace(hour=16),
            20,
            "окно получателя на сегодня закрылось в 15:00 UTC (пояс Europe/Berlin)",
        ),
        # Суббота: день окну пн–пт не принадлежит.
        (
            datetime(2026, 10, 24, 10, 0, tzinfo=UTC),
            0,
            "не день отправки: окно получателя — пн–пт 09:00–17:00 по его часам",
        ),
    ],
)
async def test_today_keeps_its_capacity_after_the_window_closed_but_not_without_a_window(
    client: AsyncClient,
    session: AsyncSession,
    viewer: dict[str, str],
    sales_module: ForecastSales,
    monkeypatch: pytest.MonkeyPatch,
    moment: datetime,
    whole: int,
    why: str,
) -> None:
    """Сегодня с ящика ушло три первых письма. Окно получателя на сегодня уже закрылось — мощность
    первой строки плана остаётся мощностью дня целиком: день отправки был, и план дня на экране —
    ушедшее за него (до 12.11.2026 был ноль: «мощность 0, план 3»). Сегодня не день отправки —
    ноль, как у любого дня без окна. В обоих случаях сегодня больше ничего не уйдёт, а
    `today.allowance` — по-прежнему то, что пускают лимиты ящиков."""
    monkeypatch.setattr(forecast_module, "datetime", _clock_at(moment))
    box = await _box(session, "sales1@mail-s.example.test", Stage.SALES)
    letters = await _letters(session, Stage.SALES)
    for _ in range(4):
        await letters.add()
    for _ in range(3):
        await letters.add(
            status=MessageStatus.SENT, sent_at=moment - timedelta(hours=3), sender_id=box.id
        )
    await session.commit()

    response = await client.get(
        URL, params={"stage": "sales", "days": 2, "back": 0}, headers=viewer
    )

    assert response.status_code == 200, response.text
    body = response.json()
    today = body["days"][0]
    assert (body["today"]["sent_first"], body["today"]["allowance"]) == (3, 20)
    assert (today["sending_day"], today["capacity_first"], today["planned_first"]) == (
        False,
        whole,
        0,
    )
    assert today["why_not"] == why


async def test_a_stopped_autosend_is_named_and_the_plan_stays(
    client: AsyncClient, session: AsyncSession, viewer: dict[str, str], sales_module: ForecastSales
) -> None:
    """Автоотправка стоит — исход письма неизвестен: прогноз называет остановку словами модуля
    продаж, а план и срок считает так, будто её сняли. Однажды на стенде строка автоотправки
    говорила «Стоит», а срок рядом обещал часы без оговорки. У доноров автоотправки нет — пусто."""
    await _box(session, "sales1@mail-s.example.test", Stage.SALES)
    letters = await _letters(session, Stage.SALES)
    for _ in range(4):
        await letters.add()
    await session.commit()
    running = (await client.get(URL, params={"stage": "sales"}, headers=viewer)).json()
    sales_module.stopped = "исход письма №7 неизвестен"

    stopped = (await client.get(URL, params={"stage": "sales"}, headers=viewer)).json()
    donors = (await client.get(URL, params={"stage": "donors"}, headers=viewer)).json()

    assert stopped["paused"] == "исход письма №7 неизвестен"
    assert (stopped["days"], stopped["queue_eta"]) == (running["days"], running["queue_eta"])
    assert donors["paused"] is None


async def test_sales_not_connected_send_nothing_and_say_why(
    client: AsyncClient, session: AsyncSession, viewer: dict[str, str], sales_module: ForecastSales
) -> None:
    sales_module.connected_now = False
    await _box(session, "sales1@mail-s.example.test", Stage.SALES)
    letters = await _letters(session, Stage.SALES)
    await letters.add()
    await session.commit()

    body = (await client.get(URL, params={"stage": "sales", "days": 1}, headers=viewer)).json()

    assert body["blocked"] is not None
    assert body["blocked"].startswith("Первые письма этапа не уходят: продажи к почте")
    assert body["days"][0]["planned_first"] == 0
    assert body["queue_eta"]["words"] == f"очередь не уходит: {body['blocked']}"


async def test_without_the_sales_module_the_forecast_does_not_guess_the_supply(
    client: AsyncClient, session: AsyncSession, viewer: dict[str, str], unregistered: None
) -> None:
    """Модуль продаж не подключён: запаса сборки прогноз не знает — пусто, а не ноль."""
    letters = await _letters(session, Stage.SALES)
    await letters.add()
    await session.commit()

    body = (await client.get(URL, params={"stage": "sales"}, headers=viewer)).json()

    assert (body["supply_extra"], body["window"], body["zone"]) == (None, None, None)
    assert body["blocked"] == "Первые письма этапа не уходят: продажи к почте ещё не подключены"


async def test_the_most_common_zone_wins_and_ties_go_by_name(
    session: AsyncSession, sales_module: ForecastSales
) -> None:
    sales_module.queued_in = {"Europe/Berlin": 2, "America/New_York": 2, None: 5}

    found = await forecast_module.forecast(session, Stage.SALES, days=1, back=0, now=NOW)

    assert found.clock.zone is not None
    assert found.clock.zone.key == "Europe/Berlin"


def test_the_frozen_clock_is_a_wednesday() -> None:
    assert date(2026, 10, 21) == TODAY
    assert TODAY.weekday() == 2


# --- день первого письма нового ящика: одно правило у мощности по дням и у прогноза --------

#: Следующая неделя — пн 26.10–вс 01.11: её спрашивает «План» недельного отчёта.
NEXT_WEEK = [date(2026, 10, 26) + timedelta(days=offset) for offset in range(7)]


async def _fresh_sales_box(session: AsyncSession) -> None:
    """Ящик продаж заведён, первого письма ещё нет; в очереди одно письмо."""
    await _box(session, "fresh@mail-s.example.test", Stage.SALES, wrote=None)
    await (await _letters(session, Stage.SALES)).add()
    await session.commit()


@pytest.mark.parametrize(
    ("now", "anchor", "weekdays"),
    [
        (NOW, date(2026, 10, 21), [15, 20, 20, 20, 20]),  # среда, 10:00 UTC — окно открыто
        (NOW.replace(hour=16), date(2026, 10, 22), [15, 15, 20, 20, 20]),  # окно закрылось
        (datetime(2026, 10, 25, 10, 0, tzinfo=UTC), date(2026, 10, 26), [5, 5, 10, 10, 15]),
    ],
)
async def test_the_week_plan_and_the_forecast_assume_the_same_first_letter_day(
    session: AsyncSession,
    sales_module: ForecastSales,
    now: datetime,
    anchor: date,
    weekdays: list[int],
) -> None:
    """Среда в окне — первое письмо сегодня; среда после окна — в четверг; воскресенье — в
    понедельник. Мощность по дням следующей недели с этим предположением — та же, что у прогноза на
    те же даты: день первого письма считается от минуты вопроса, а не от первого спрошенного дня."""
    await _fresh_sales_box(session)

    found = await capacity.capacity(
        session, Stage.SALES, NEXT_WEEK, project_first_letter=True, now=now
    )
    planned = await forecast_module.forecast(
        session, Stage.SALES, days=(NEXT_WEEK[-1] - now.date()).days + 1, back=0, now=now
    )

    assert await capacity.first_letter_day(session, Stage.SALES, now) == anchor
    shown = {day.day: day for day in planned.days}
    sending = [day for day in found.days if shown[day.day].sending]
    assert [day.letters for day in sending] == weekdays
    assert [day.letters for day in sending] == [shown[day.day].capacity for day in sending]


async def test_without_projection_capacity_is_the_rule_of_the_screen(
    session: AsyncSession, sales_module: ForecastSales
) -> None:
    """Без предположения — правило экрана «Домены рассылки»: ящик без первого письма на первой
    ступени, у домена — свой лимит. «План» недельного отчёта продаж просит предположение, как
    прогноз (`weekly_counts.runway`, `now`): их совпадение — `tests/test_sales_mailing_capacity.py`."""
    await _fresh_sales_box(session)
    await _box(session, "seasoned@mail-t.example.test", Stage.SALES)
    session.add(SendingDomainModel(domain="mail-t.example.test", stage=Stage.SALES, daily_limit=12))
    await session.commit()

    plain = await capacity.capacity(session, Stage.SALES, NEXT_WEEK[:5])

    assert plain.boxes == 2
    assert [day.letters for day in plain.days] == [17] * 5
