"""Цепочка из трёх писем: сроки, захват, отправка и всё, что её обрывает.

Проверяется на настоящей базе то, чего заглушками не увидеть: добивка
не уходит дважды, не уходит ответившему, идёт с того же ящика и ложится
в тот же тред. Заодно правило, которое легко потерять при правке: срок
следующего письма назначает сама отправка, а не вызывающий.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from backend.config import outreach as outreach_cfg
from backend.features.core.domain import MessageStatus, Stage, SuppressionReason
from backend.features.core.models.donor import ContactModel, DonorModel
from backend.features.core.models.ops import SuppressionModel
from backend.features.core.models.outreach import CampaignModel, MessageModel, ThreadModel
from backend.features.letters import template
from backend.features.letters.chain import MAX_STEPS, cadence, due_after, planned
from backend.features.letters.followups import Chain, send_due
from backend.features.letters.sending import Sending
from backend.features.letters.transport import NullTransport, Outgoing
from backend.features.outreach import followup_caps
from backend.features.outreach.repository import OutreachRepository
from backend.features.replies.repository import ReplyRepository
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from tests.conftest import FILLED, make_donor, make_sender

NOW = datetime(2026, 9, 21, 12, 0, tzinfo=UTC)


async def _chain_start(
    session: AsyncSession,
    *,
    host: str = "donor.example.test",
    followup_days: list[int] | None = None,
) -> tuple[MessageModel, CampaignModel]:
    """Первое письмо, отправленное по-настоящему: с ящиком, тредом и сроком."""
    domain = await make_donor(session, host, email=f"editor@{host}")
    campaign = CampaignModel(
        name=f"Рассылка {host}", stage=Stage.DONORS, status="draft", followup_days=followup_days
    )
    session.add(campaign)
    await session.flush()
    thread = ThreadModel(domain_id=domain.id, campaign_id=campaign.id)
    session.add(thread)
    await session.flush()
    email_id = await session.scalar(
        select(ContactModel.id).where(ContactModel.domain_id == domain.id)
    )
    message = MessageModel(
        campaign_id=campaign.id,
        thread_id=thread.id,
        domain_id=domain.id,
        contact_id=email_id,
        step=0,
        status=MessageStatus.QUEUED,
        subject="Advertising rates",
        body=f"Hi there,\n\n{FILLED['OUTREACH_POSTAL_ADDRESS']} {FILLED['OUTREACH_UNSUBSCRIBE_URL']}",
        idempotency_key=f"donors:{host}:0",
    )
    session.add(message)
    await make_sender(session, f"anna@mail-{host}")
    await session.flush()
    await Sending(session, NullTransport(), now=NOW).send(message.id)
    await session.refresh(message)
    return message, campaign


class TestCadence:
    def test_default_comes_from_settings(self) -> None:
        assert cadence(None) == outreach_cfg.FOLLOWUP_DAYS

    def test_campaign_overrides_it(self) -> None:
        """Сроки задаёт человек при создании рассылки: их подбирают
        по отклику, и настройка, общая на всё, для этого не годится."""
        assert cadence([1, 3]) == (1, 3)

    def test_first_followup_counts_from_the_previous_letter(self) -> None:
        when = due_after(NOW, step=0, days=[7, 14])

        assert when == NOW + timedelta(days=7)

    def test_chain_ends_after_the_last_step(self) -> None:
        """У последнего письма срока нет: пустой срок и означает конец."""
        assert due_after(NOW, step=MAX_STEPS - 1, days=[7, 14]) is None

    def test_short_cadence_ends_the_chain_early(self) -> None:
        """Одна добивка вместо двух — законная настройка, а не ошибка."""
        assert due_after(NOW, step=1, days=[7]) is None

    @pytest.mark.parametrize("days", [[0, 0], [0, 7], [-3, 7]])
    def test_less_than_a_day_never_means_right_away(
        self, days: list[int], caplog: pytest.LogCaptureFixture
    ) -> None:
        """Аудит 10.10.2026: «через 0 дней» давало срок, равный отправке, и ближайший
        проход слал обе добивки вслед за письмом — три письма донору за час. Такой срок
        цепочку обрывает, и это видно в журнале; следующая добивка без первой не уходит."""
        assert due_after(NOW, step=0, days=days) is None
        assert planned(days) == ()
        assert "добивка 1 не назначена" in caplog.text

    def test_a_bad_second_term_cuts_only_the_second_followup(self) -> None:
        assert due_after(NOW, step=0, days=[7, 0]) == NOW + timedelta(days=7)
        assert due_after(NOW, step=1, days=[7, 0]) is None
        assert planned([7, 0]) == (7,)

    def test_planned_is_what_due_after_schedules(self) -> None:
        """Сроки на экране (`planned`) и сроки отправки (`due_after`) — одно правило:
        у рассылки с одной добивкой второй нет ни там, ни там."""
        assert planned([7]) == (7,)
        assert planned(None) == outreach_cfg.FOLLOWUP_DAYS[: MAX_STEPS - 1]
        assert [due_after(NOW, step=step, days=[3, 5]) for step in range(MAX_STEPS)] == [
            NOW + timedelta(days=3),
            NOW + timedelta(days=5),
            None,
        ]


class TestTemplates:
    @pytest.mark.parametrize("step", [1, 2])
    def test_followup_is_signed_and_names_the_site(self, step: int) -> None:
        """Добивка подписана и говорит, о каком сайте речь: без этого
        напоминание в треде читается как чужое письмо. Юридического блока
        нет — он снят 23.09.2026; адрес отправителя — строкой подписи, как
        в первом письме (11.10.2026)."""
        parsed = template.followup(step)

        assert "{{sender_name}}" in parsed.zone("signature").text
        assert "{{postal_address}}" in parsed.zone("signature").text
        assert "{{host}}" in parsed.zone("reminder").text
        assert "legal" not in {z.name for z in parsed.zones}

    def test_no_zone_goes_to_the_model(self) -> None:
        """Добивку модель не трогает — решение 21.09.2026."""
        assert template.followup(1).of_kind(template.ZoneKind.REWRITE) == ()

    def test_missing_step_is_loud(self) -> None:
        with pytest.raises(template.TemplateError, match="шага 9"):
            template.followup(9)


class TestSendingPlansTheChain:
    async def test_first_letter_gets_a_due_date(
        self, session: AsyncSession, filled_legal: None
    ) -> None:
        """Срок назначает сама отправка. Иначе третий вызывающий однажды
        забудет, и цепочка молча не начнётся."""
        message, _ = await _chain_start(session, followup_days=[7, 14])

        assert message.next_action_at == NOW + timedelta(days=7)

    async def test_campaign_cadence_wins(self, session: AsyncSession, filled_legal: None) -> None:
        message, _ = await _chain_start(session, host="fast.example.test", followup_days=[1, 2])

        assert message.next_action_at == NOW + timedelta(days=1)

    async def test_zero_days_campaign_sends_no_followup_after_the_letter(
        self, session: AsyncSession, filled_legal: None
    ) -> None:
        """Рассылка «через 0 дней», заведённая до проверки сроков, лежит в базе: её письмо
        уходит без срока добивки, и проход через час не шлёт ничего (аудит 10.10.2026)."""
        message, _ = await _chain_start(session, host="zero.example.test", followup_days=[0, 0])

        report = await send_due(
            session, transport=NullTransport(), limit=5, now=NOW + timedelta(hours=1)
        )

        assert message.next_action_at is None
        assert report.sent == 0

    async def test_default_cadence_is_day_7_and_day_14(
        self, session: AsyncSession, filled_legal: None
    ) -> None:
        """Сроки добивок — по ТЗ. Срок считается от предыдущего письма, и прежнее
        умолчание «7,14» отправляло вторую добивку на 21-й день — позже, чем требует ТЗ
        (сверка ТЗ 12.10.2026). Рассылка без своих сроков берёт умолчание настроек."""
        first, _ = await _chain_start(session, host="spec.example.test")
        assert first.next_action_at == NOW + timedelta(days=7)

        await send_due(session, transport=NullTransport(), limit=5, now=first.next_action_at)

        followup = await session.scalar(select(MessageModel).where(MessageModel.step == 1))
        assert followup is not None
        assert followup.next_action_at == NOW + timedelta(days=14)


class TestClaiming:
    async def test_due_letter_is_claimed_once(
        self, session: AsyncSession, filled_legal: None
    ) -> None:
        """Захват гасит срок тем же запросом, которым выбирает строку:
        второй проход не должен увидеть ту же добивку."""
        message, _ = await _chain_start(session, followup_days=[1, 2])
        later = NOW + timedelta(days=2)

        first = await Chain(session, now=later).claim()
        second = await Chain(session, now=later).claim()

        assert first is not None
        assert first.previous_id == message.id
        assert first.step == 1
        assert second is None
        await session.refresh(message)
        assert message.next_action_at is None

    async def test_equal_dates_go_in_letter_order(
        self, session: AsyncSession, filled_legal: None
    ) -> None:
        """Письма, ушедшие в один миг, ждут добивку до одного срока — первой берётся
        старшая строка, а не та, что база отдала первой. Сверка продаж 11.10.2026:
        их тест на двух лидах одной компании плавал на порядке добивок."""
        older, _ = await _chain_start(session, host="one.example.test", followup_days=[1, 2])
        newer, _ = await _chain_start(session, host="two.example.test", followup_days=[1, 2])
        assert older.next_action_at == newer.next_action_at
        # Старшая строка переписана: её новая версия ложится в таблице после младшей,
        # и порядок одного срока база берёт уже оттуда.
        await session.execute(
            update(MessageModel)
            .where(MessageModel.id == older.id)
            .values(next_action_at=older.next_action_at)
        )
        later = NOW + timedelta(days=2)

        claimed = [await Chain(session, now=later).claim() for _ in range(2)]

        assert [c.previous_id if c else None for c in claimed] == [older.id, newer.id]

    async def test_not_due_yet_is_left_alone(
        self, session: AsyncSession, filled_legal: None
    ) -> None:
        await _chain_start(session, followup_days=[7, 14])

        assert await Chain(session, now=NOW + timedelta(days=1)).claim() is None

    async def test_anchor_is_the_first_letter(
        self, session: AsyncSession, filled_legal: None
    ) -> None:
        """Якорь треда — наш `Message-ID` первого письма: у донора цепочка
        должна лежать одной веткой, а не лесенкой вложенных ответов."""
        message, _ = await _chain_start(session, followup_days=[1, 2])

        claimed = await Chain(session, now=NOW + timedelta(days=2)).claim()

        assert claimed is not None
        assert claimed.anchor == message.internet_message_id


class TestWhatStopsTheChain:
    async def test_reply_clears_the_pending_date(
        self, session: AsyncSession, filled_legal: None
    ) -> None:
        """Добивка не лежит в очереди заранее — она рождается по сроку.
        Пока срок цел, ответивший донор получит следующее письмо."""
        message, _ = await _chain_start(session, followup_days=[1, 2])

        stopped = await ReplyRepository(session).stop_chain(message.thread_id)
        await session.flush()
        await session.refresh(message)

        assert stopped == 1
        assert message.next_action_at is None
        assert await Chain(session, now=NOW + timedelta(days=2)).claim() is None

    async def test_suppressed_donor_gets_no_followup(
        self, session: AsyncSession, filled_legal: None
    ) -> None:
        """Донор отписался между первым письмом и сроком добивки."""
        message, _ = await _chain_start(session, followup_days=[1, 2])
        session.add(
            SuppressionModel(
                domain_id=message.domain_id,
                reason=SuppressionReason.UNSUBSCRIBED,
                stage=Stage.DONORS,
            )
        )
        await session.flush()

        report = await send_due(
            session, transport=NullTransport(), limit=5, now=NOW + timedelta(days=2)
        )

        assert report.stopped == 1
        assert report.sent == 0
        followup = await session.scalar(select(MessageModel).where(MessageModel.step == 1))
        assert followup is not None
        assert followup.status is MessageStatus.STOPPED


class TestDecisionChangedMidChain:
    """Человек передумал между первым письмом и добивкой (Anthony,
    24.09.2026): отклонил — цепочка кончается, вернул на рассмотрение —
    ждёт, но не обрывается."""

    async def _set_review(self, session: AsyncSession, domain_id: int, review: str | None) -> None:
        donor = await session.scalar(select(DonorModel).where(DonorModel.domain_id == domain_id))
        assert donor is not None
        donor.review = review
        await session.flush()

    async def test_rejected_mid_chain_gets_no_followup(
        self, session: AsyncSession, filled_legal: None
    ) -> None:
        message, _ = await _chain_start(session, followup_days=[1, 2])
        await self._set_review(session, message.domain_id, "rejected")

        report = await send_due(
            session, transport=NullTransport(), limit=5, now=NOW + timedelta(days=2)
        )

        assert report.stopped == 1
        assert report.sent == 0

    async def test_back_on_review_mid_chain_waits(
        self, session: AsyncSession, filled_legal: None
    ) -> None:
        message, _ = await _chain_start(session, followup_days=[1, 2])
        await self._set_review(session, message.domain_id, None)

        report = await send_due(
            session, transport=NullTransport(), limit=5, now=NOW + timedelta(days=2)
        )

        assert report.postponed == 1
        assert report.stopped == 0


class TestThePass:
    async def test_followup_goes_out_in_the_same_thread(
        self, session: AsyncSession, filled_legal: None
    ) -> None:
        first, _ = await _chain_start(session, followup_days=[1, 2])
        later = NOW + timedelta(days=2)

        report = await send_due(session, transport=NullTransport(), limit=5, now=later)

        assert report.sent == 1
        followup = await session.scalar(select(MessageModel).where(MessageModel.step == 1))
        assert followup is not None
        assert followup.status is MessageStatus.SENT
        assert followup.thread_id == first.thread_id
        # Тот же ящик: менять его на середине переписки значит попасть
        # в спам и запутать собеседника.
        assert followup.sender_id == first.sender_id
        # И сразу назначен срок последнего письма цепочки.
        assert followup.next_action_at == later + timedelta(days=2)

    async def test_followup_keeps_the_subject_the_first_letter_went_with(
        self, session: AsyncSession, filled_legal: None
    ) -> None:
        """Тема первого письма могла быть поправлена на экране — у этого
        она «Advertising rates», а у шаблона добивки «Guest article on …».
        Добивка чужой темой легла бы у донора отдельной веткой."""
        first, _ = await _chain_start(session, followup_days=[1, 2])

        await send_due(session, transport=NullTransport(), limit=5, now=NOW + timedelta(days=2))

        followup = await session.scalar(select(MessageModel).where(MessageModel.step == 1))
        assert followup is not None
        assert followup.subject == first.subject == "Advertising rates"

    async def test_transport_gets_the_thread_anchor(
        self, session: AsyncSession, filled_legal: None
    ) -> None:
        """Якорь доезжает до самой почты, а не остаётся в наших полях.

        Проверяется на границе с транспортом: настоящего транспорта ещё
        нет, и без этой проверки заголовок цепочки появился бы только
        в замысле — у донора три письма легли бы отдельными.
        """

        class Recording(NullTransport):
            def __init__(self) -> None:
                self.seen: list[Outgoing] = []

            async def send(self, outgoing: Outgoing) -> str:
                self.seen.append(outgoing)
                return await super().send(outgoing)

        first, _ = await _chain_start(session, followup_days=[1, 2])
        transport = Recording()

        await send_due(session, transport=transport, limit=1, now=NOW + timedelta(days=2))

        assert [out.in_reply_to for out in transport.seen] == [first.internet_message_id]

    async def test_chain_ends_after_the_last_step(
        self, session: AsyncSession, filled_legal: None
    ) -> None:
        await _chain_start(session, followup_days=[1, 1])

        await send_due(session, transport=NullTransport(), limit=5, now=NOW + timedelta(days=2))
        await send_due(session, transport=NullTransport(), limit=5, now=NOW + timedelta(days=4))
        # Третьего письма нет и быть не может: потолок цепочки жёсткий.
        report = await send_due(
            session, transport=NullTransport(), limit=5, now=NOW + timedelta(days=9)
        )

        assert report.sent == 0
        steps = sorted(
            row.step for row in (await session.execute(select(MessageModel))).scalars().all()
        )
        assert steps == [0, 1, 2]

    async def test_hourly_lane_postpones_instead_of_bursting(
        self, session: AsyncSession, filled_legal: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Сотня подошедших добивок не уходит пачкой за минуту:
        почтовая платформа смотрит на скорость, а не на объём. Часовой потолок — верхняя
        граница и при паузе ящика (16.11.2026): пауза после добивки (15 мин ±50%) прошла,
        а часовой запас — нет, и следующая добивка ждёт час."""
        monkeypatch.setattr(outreach_cfg, "FOLLOWUP_PER_SENDER_PER_HOUR", 1)
        monkeypatch.setattr(outreach_cfg, "FOLLOWUP_GAP_MIN", 15)
        first, _ = await _chain_start(session, followup_days=[1, 1])
        later = NOW + timedelta(days=2)
        await send_due(session, transport=NullTransport(), limit=5, now=later)

        second, _ = await _chain_start(session, host="other.example.test", followup_days=[1, 1])
        second.sender_id = first.sender_id
        await session.flush()
        rested = later + timedelta(minutes=30)
        report = await send_due(session, transport=NullTransport(), limit=5, now=rested)

        assert (report.sent, report.postponed, report.resting) == (0, 1, 0)
        await session.refresh(second)
        assert second.next_action_at == rested + timedelta(hours=1)

    async def test_daily_cap_postpones_the_rest_until_tomorrow(
        self, session: AsyncSession, filled_legal: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Завал добивок не уходит с ящика за день: сверх суточного потолка добивка ждёт следующих
        суток (UTC), а не следующего часа — и наутро, в рабочие часы донора, уходит. 09.11.2026
        без этого потолка ящик отдал за день в разы больше своего дневного лимита первых писем."""
        monkeypatch.setattr(outreach_cfg, "FOLLOWUP_PER_SENDER_PER_DAY", 1)
        first, _ = await _chain_start(session, followup_days=[1, 1])
        later = NOW + timedelta(days=2)
        await send_due(session, transport=NullTransport(), limit=5, now=later)
        second, _ = await _chain_start(session, host="other.example.test", followup_days=[1, 1])
        second.sender_id = first.sender_id
        await session.flush()

        # Через два часа часовой запас снова есть, а суточный выбран: ждать — до завтра.
        evening = later + timedelta(hours=2)
        report = await send_due(session, transport=NullTransport(), limit=5, now=evening)

        assert (report.sent, report.postponed, dict(report.capped)) == (0, 1, {first.sender_id: 1})
        assert (
            f"до завтра по суточному потолку — 1: ящик №{first.sender_id} — 1" in report.as_report
        )
        await session.refresh(second)
        tomorrow = datetime(2026, 9, 24, tzinfo=UTC)
        assert second.next_action_at == tomorrow

        # Полночь UTC — ночь у донора: окно его рабочих часов (`followup_window.py`) — с 09:00.
        morning = await send_due(
            session, transport=NullTransport(), limit=5, now=tomorrow + timedelta(hours=8)
        )

        assert (morning.sent, morning.capped.total()) == (1, 0)
        assert "суточному потолку" not in morning.as_report

    async def test_daily_cap_counts_chain_followups_only(
        self, session: AsyncSession, filled_legal: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Первое письмо того же дня места в суточном потолке добивок не занимает: у него свой
        дневной лимит. Иначе новый донор отнимал бы добивку у начатой цепочки. Ушло оно час
        назад: пауза ящика после него (`followup_pace.py`) уже прошла."""
        monkeypatch.setattr(outreach_cfg, "FOLLOWUP_PER_SENDER_PER_DAY", 1)
        first, _ = await _chain_start(session, followup_days=[1, 1])
        later = NOW + timedelta(days=2)
        fresh, _ = await _chain_start(session, host="fresh.example.test", followup_days=[5, 5])
        await session.execute(
            update(MessageModel)
            .where(MessageModel.id == fresh.id)
            .values(sender_id=first.sender_id, sent_at=later - timedelta(hours=1))
        )

        report = await send_due(session, transport=NullTransport(), limit=5, now=later)

        assert (report.sent, report.capped.total()) == (1, 0)
        assert await followup_caps.today_of(session, first.sender_id, later) == 1

    async def test_a_zero_daily_cap_holds_every_followup(
        self, session: AsyncSession, filled_legal: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Потолок ноль — добивки стоят, сроки целы: так их останавливают настройкой, не теряя."""
        monkeypatch.setattr(outreach_cfg, "FOLLOWUP_PER_SENDER_PER_DAY", 0)
        first, _ = await _chain_start(session, followup_days=[1, 1])
        later = NOW + timedelta(days=2)

        report = await send_due(session, transport=NullTransport(), limit=5, now=later)

        assert (report.sent, report.capped.total()) == (0, 1)
        await session.refresh(first)
        assert first.next_action_at == datetime(2026, 9, 24, tzinfo=UTC)

    async def test_sent_followups_do_not_eat_the_daily_cap(
        self, session: AsyncSession, filled_legal: None
    ) -> None:
        """Дневной кап ящика считает первые письма: иначе каждая цепочка
        отнимает нового донора (решение 21.09.2026)."""
        first, _ = await _chain_start(session, followup_days=[1, 2])
        later = NOW + timedelta(days=2)
        await send_due(session, transport=NullTransport(), limit=5, now=later)

        for_cap = await OutreachRepository(session).sent_today(now=later, first_only=True)
        everything = await OutreachRepository(session).sent_today(now=later)

        assert for_cap == {}  # первое письмо ушло позавчера
        assert everything[first.sender_id] == 1  # а добивка сегодня
