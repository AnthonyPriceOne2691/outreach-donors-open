"""Строки базы для тестов недельного отчёта продаж (срез 6.3): лиды с моментом заведения,
письма цепочки и ответы с моментом по Москве, передачи, ящики продаж и строки их здоровья —
прямо в базу, без загрузки, сборки и отправки.

Неделя — выдуманная: с понедельника 1 марта по воскресенье 7 марта 2027 года; Москва —
UTC+3. Тексты и адреса выдуманы (`*.example.test`).
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from backend.config import sales as cfg
from backend.features.core import usage
from backend.features.core.domain import MessageStatus, ReplyKind, SenderStatus, Stage
from backend.features.core.models.domain import DomainModel
from backend.features.core.models.outreach import (
    MessageModel,
    ReplyModel,
    SenderHealthModel,
    SenderModel,
    SendingDomainModel,
    ThreadModel,
)
from backend.features.sales import handoff, weekly, weekly_counts, weekly_text
from backend.features.sales.models import (
    LeadSource,
    LeadStatus,
    SalesHandoffModel,
    SalesLeadModel,
    SalesThreadModel,
)
from backend.features.sales.weekly import Week
from sqlalchemy.ext.asyncio import AsyncSession
from tests.test_sales_funnel_rows import Lead, Rows
from tests.test_sales_handoff_rows import sales_dialog

#: Москва — своим поясом, а не поясом кода: мутант «неделя по UTC» сдвинул бы и данные теста.
MSK = ZoneInfo("Europe/Moscow")
WEEK = Week(date(2027, 3, 1))
#: Отчёт собирается в понедельник следующей недели — в 09:13 по Москве.
BUILT = datetime(2027, 3, 8, 9, 13, tzinfo=MSK)
_GONE = (MessageStatus.SENT, MessageStatus.DELIVERED, MessageStatus.BOUNCED)

#: Снимок разбора ответа продаж: вид назван, человека ответ не ждёт.
SETTLED = {"stage": "sales", "kind": "question", "waits": False}


def msk(day: int, hour: int = 12, minute: int = 0, *, month: int = 3) -> datetime:
    """Момент по Москве в выдуманном 2027 году."""
    return datetime(2027, month, day, hour, minute, tzinfo=MSK)


class WeekRows:
    """Заводит строки недели в базе теста; гипотезы, диалоги и рассылки — как у воронки."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self._rows = Rows(session)
        self._keys = 0

    async def hypothesis(self, name: str) -> int:
        return await self._rows.hypothesis(name)

    async def lead(
        self,
        hypothesis_id: int,
        email: str,
        *,
        at: datetime,
        status: LeadStatus = LeadStatus.READY,
        company: str | None = None,
        name: str | None = None,
    ) -> Lead:
        """Лид с диалогом продаж, заведённый в момент `at`."""
        lead = await self._rows.lead(hypothesis_id, email)
        row = await self.session.get(SalesLeadModel, lead.lead_id)
        assert row is not None
        row.created_at, row.status, row.company, row.name = at, status, company, name
        await self.session.flush()
        return lead

    async def loaded(
        self, hypothesis_id: int, email: str, *, at: datetime, status: LeadStatus
    ) -> int:
        """Лид, только загруженный: без диалога и писем; домен адреса — свой у каждого."""
        domain = DomainModel(host=email.split("@", 1)[1])
        self.session.add(domain)
        await self.session.flush()
        lead = SalesLeadModel(
            hypothesis_id=hypothesis_id,
            domain_id=domain.id,
            email=email,
            language="en",
            source=LeadSource.IMPORT,
            status=status,
            created_at=at,
        )
        self.session.add(lead)
        await self.session.flush()
        return lead.id

    async def letter(
        self,
        lead: Lead,
        *,
        step: int,
        status: MessageStatus,
        at: datetime,
        answers: ReplyModel | None = None,
    ) -> MessageModel:
        """Письмо диалога; ушедшее — с временем ухода `at`, в очереди — записанное в `at`."""
        self._keys += 1
        gone = status in _GONE
        message = MessageModel(
            campaign_id=lead.campaign_id,
            thread_id=lead.thread_id,
            domain_id=lead.domain_id,
            contact_id=None,
            answers_reply_id=None if answers is None else answers.id,
            step=step,
            status=status,
            subject="A made-up question",
            body="A made-up letter.",
            created_at=at,
            sent_at=at if gone else None,
            idempotency_key=f"weekly-test:{lead.email}:{step}:{self._keys}",
        )
        self.session.add(message)
        await self.session.flush()
        return message

    async def reply(
        self,
        lead: Lead,
        kind: ReplyKind,
        *,
        at: datetime,
        snapshot: dict[str, Any] | None = None,
    ) -> ReplyModel:
        reply = ReplyModel(
            thread_id=lead.thread_id,
            kind=kind,
            raw_body="A made-up reply.",
            from_email=lead.email,
            subject="Re: A made-up question",
            model_parse=snapshot,
            created_at=at,
        )
        self.session.add(reply)
        await self.session.flush()
        return reply

    async def hand_off(
        self, lead: Lead, *, at: datetime, link: str | None = None
    ) -> SalesHandoffModel:
        """Передача заведена в момент `at`; `link` — что получил телемаркетолог."""
        row = SalesHandoffModel(
            thread_id=lead.thread_id, lead_id=lead.lead_id, notified_link=link, created_at=at
        )
        self.session.add(row)
        await self.session.flush()
        return row

    async def box(
        self,
        email: str,
        *,
        enabled: bool = True,
        cap: int = 20,
        started: datetime | None = None,
        stage: Stage = Stage.SALES,
    ) -> SenderModel:
        """Ящик направления; `started` — начало разгона (пусто — разгон кончен)."""
        box = SenderModel(
            domain=email.split("@", 1)[1],
            email=email,
            stage=stage,
            daily_cap=cap,
            status=SenderStatus.FREE if enabled else SenderStatus.PAUSED,
            enabled=enabled,
            warmup_started_at=started,
        )
        self.session.add(box)
        await self.session.flush()
        return box

    async def domain(
        self, name: str, *, limit: int, young_until: datetime | None = None
    ) -> SendingDomainModel:
        row = SendingDomainModel(
            domain=name, stage=Stage.SALES, daily_limit=limit, young_until=young_until
        )
        self.session.add(row)
        await self.session.flush()
        return row

    async def health(
        self, box: SenderModel, kind: str, *, at: datetime, detail: str | None = None
    ) -> None:
        self.session.add(SenderHealthModel(sender_id=box.id, kind=kind, at=at, detail=detail))
        await self.session.flush()


async def test_weekly_legacy_reply_uses_saved_handoff(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Старый диалог получает гипотезу после передачи, неделя определяется ответом."""
    monkeypatch.setattr(cfg, "ENABLED", True)
    dialog = await sales_dialog(session)
    dialog.reply.created_at = msk(7, 23, 59)
    dialog.reply.model_parse = SETTLED
    await session.flush()
    assert await session.get(SalesThreadModel, dialog.thread.id) is None
    assert await weekly_counts.replies(session, WEEK.period) == {}

    queued: list[int] = []
    transfer = await handoff.start(session, dialog.thread.id, enqueue=queued.append)
    assert queued == [transfer.id]
    assert transfer.lead_id == dialog.lead.id
    transfer.created_at = msk(8, 0)
    await session.flush()

    report = await weekly.build(session, WEEK, now=BUILT)
    numbers = {row.hypothesis_id: row.numbers for row in report.rows}
    assert numbers[dialog.lead.hypothesis_id].replies["question"] == 1
    assert report.total.answers == 1
    assert report.total.handed == 0
    assert await weekly_counts.replies(session, WEEK.next.period) == {}


async def test_weekly_linked_reply_is_counted_once_with_or_without_handoff(
    session: AsyncSession,
) -> None:
    rows = WeekRows(session)
    hypothesis = await rows.hypothesis("Обычный диалог")
    lead = await rows.lead(hypothesis, "lead@linked.example.test", at=msk(1))
    await rows.reply(lead, ReplyKind.HUMAN, at=msk(2), snapshot=SETTLED)
    expected = {hypothesis: {"question": 1}}
    assert await weekly_counts.replies(session, WEEK.period) == expected
    await rows.hand_off(lead, at=msk(3))
    assert await weekly_counts.replies(session, WEEK.period) == expected


async def test_weekly_legacy_and_linked_threads_of_one_lead(session: AsyncSession) -> None:
    """Каждый из двух ответов одного лида учитывается ровно один раз."""
    dialog = await sales_dialog(session)
    dialog.reply.created_at = msk(2)
    dialog.reply.model_parse = SETTLED
    session.add(
        SalesHandoffModel(thread_id=dialog.thread.id, lead_id=dialog.lead.id, created_at=msk(3))
    )
    thread = ThreadModel(domain_id=dialog.lead.domain_id, campaign_id=dialog.thread.campaign_id)
    session.add(thread)
    await session.flush()
    session.add(
        SalesThreadModel(
            thread_id=thread.id,
            lead_id=dialog.lead.id,
            language="ru",
            chain_version="weekly-test",
        )
    )
    session.add(
        ReplyModel(
            thread_id=thread.id,
            kind=ReplyKind.HUMAN,
            raw_body="Другой ответ.",
            from_email=dialog.lead.email,
            subject="Вопрос",
            created_at=msk(4),
        )
    )
    await session.flush()
    counts = await weekly_counts.replies(session, WEEK.period)
    assert counts == {dialog.lead.hypothesis_id: {"question": 1, weekly_counts.UNPARSED: 1}}
    report = await weekly.build(session, WEEK, now=BUILT)
    assert report.total.answers == 2


async def test_weekly_ambiguous_contact_has_no_inferred_hypothesis(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cfg, "ENABLED", True)
    dialog = await sales_dialog(session)
    dialog.reply.created_at = msk(2)
    other = await WeekRows(session).hypothesis("Другой возможный лид")
    session.add(
        SalesLeadModel(
            hypothesis_id=other,
            domain_id=dialog.lead.domain_id,
            contact_id=dialog.contact.id,
            email=dialog.lead.email,
            source=LeadSource.IMPORT,
            status=LeadStatus.READY,
        )
    )
    await session.flush()
    queued: list[int] = []
    with pytest.raises(handoff.HandoffError, match="лидов продаж несколько"):
        await handoff.start(session, dialog.thread.id, enqueue=queued.append)
    assert queued == []
    assert await weekly_counts.replies(session, WEEK.period) == {}
    report = await weekly.build(session, WEEK, now=BUILT)
    assert report.total.answers == 0


async def test_weekly_expense_requires_reply_usage(session: AsyncSession) -> None:
    """Письмо видно в отправках, расход появляется после разбора ответа."""
    rows = WeekRows(session)
    hypothesis = await rows.hypothesis("Проверка расхода недели")
    lead = await rows.lead(hypothesis, "lead@weekly-cost.example.test", at=msk(2))
    await rows.letter(lead, step=0, status=MessageStatus.DELIVERED, at=msk(3))

    report = await weekly.build(session, WEEK, now=BUILT)
    assert report.expense == weekly_counts.Expense(letters=1)
    sent = (
        "лиды первого письма недели: отправлено — 1; "
        "писем по шагам цепочки: 1-е — 1, 2-е — 0, 3-е — 0"
    )
    assert weekly_text.sections(report, fold=True)[1].lines == [sent]
    message = weekly_text.message(report)
    assert f"2. Отправки: {sent}\n3. Доставляемость:" in message
    assert "Расход за" not in message
    table = weekly_text.to_csv(report).decode("utf-8-sig").splitlines()
    assert "отправки;Всего;писем, 1-й шаг;1" in table
    assert not any(line.startswith("расход;") for line in table)

    parsed = usage.model_row(session, operation="sales_reply_kind", tokens=17)
    parsed.created_at = msk(4)
    await session.flush()
    report = await weekly.build(session, WEEK, now=BUILT)
    assert report.expense == weekly_counts.Expense(1, 1, 17)
    cost = "Расход за неделю — писем 1, разборов ответов 1, токенов 17"
    assert weekly_text.sections(report, fold=True)[1].lines == [sent, cost]
    assert weekly_text.message(report).count(cost) == 1
    table = weekly_text.to_csv(report).decode("utf-8-sig").splitlines()
    assert [line for line in table if line.startswith("расход;")] == [
        "расход;Всего;писем за неделю;1",
        "расход;Всего;разборов ответов за неделю;1",
        "расход;Всего;токенов за неделю;17",
    ]
