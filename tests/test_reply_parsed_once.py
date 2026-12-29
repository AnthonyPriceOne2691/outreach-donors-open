"""Два обработчика одного ответа донора в независимых транзакциях PostgreSQL."""

from __future__ import annotations

import asyncio
from datetime import datetime
from decimal import Decimal

import pytest
from backend.features.core.domain import DonorStatus, ReplyKind, Stage
from backend.features.core.models.domain import DomainModel
from backend.features.core.models.donor import DonorModel
from backend.features.core.models.outreach import CampaignModel, ReplyModel, ThreadModel
from backend.features.replies import pipeline
from backend.features.replies.extract import ExtractClient, Extracted
from backend.features.replies.inbound import Incoming
from backend.features.replies.pipeline import Parser
from backend.features.replies.repository import ReplyRepository
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession
from tests.committed_db import committed_sessions


class CountingModel(ExtractClient):
    def __init__(self) -> None:
        self.calls = 0
        self.entered = asyncio.Event()
        self.resume = asyncio.Event()
        self.answer = Extracted(
            price_white=Decimal("250"), currency="EUR", confidence=0.95, tokens_spent=17
        )

    async def extract(self, incoming: Incoming) -> Extracted:
        assert "250 EUR" in incoming.text
        self.calls += 1
        self.entered.set()
        if self.calls == 1:
            await self.resume.wait()
        return self.answer


async def _reply(session: AsyncSession) -> int:
    domain = DomainModel(host="parse-once.example")
    campaign = CampaignModel(stage=Stage.DONORS, name="Разбор ответа")
    session.add_all([domain, campaign])
    await session.flush()
    thread = ThreadModel(domain_id=domain.id, campaign_id=campaign.id)
    session.add_all([thread, DonorModel(domain_id=domain.id, status=DonorStatus.SUITABLE, dr=40)])
    await session.flush()
    reply = ReplyModel(
        thread_id=thread.id,
        kind=ReplyKind.HUMAN,
        raw_body="Placement is 250 EUR.",
        from_email="editor@parse-once.example",
    )
    session.add(reply)
    await session.commit()
    return reply.id


@pytest.mark.asyncio
@pytest.mark.parametrize("manual", [False, True], ids=["parallel", "human-decision"])
async def test_two_workers_call_model_once(manual: bool) -> None:
    model = CountingModel()
    async with committed_sessions() as factory:
        async with factory() as first, factory() as second:
            reply_id = await _reply(first)
            repo = ReplyRepository(second)
            cached = await repo.reply(reply_id)
            task = asyncio.create_task(Parser(first, model).parse(reply_id))
            try:
                async with asyncio.timeout(5):
                    await model.entered.wait()
                    duplicate = await Parser(second, model).parse(reply_id)
                    assert model.calls == 1
                    assert duplicate.skipped
                    assert duplicate.tokens_spent == 0
                    assert not duplicate.stored_price
                    if manual:
                        await repo.confirm(
                            cached,
                            by="operator",
                            price_white=Decimal("180"),
                            price_grey=None,
                            currency="EUR",
                            payment_methods=None,
                        )
                    await second.commit()
            finally:
                model.resume.set()
                result = await asyncio.wait_for(task, timeout=5)
            assert result.tokens_spent == 17
            assert result.stored_price is not manual
            assert bool(result.skipped) is manual
            assert result.reply_id == reply_id
            await first.commit()
            repeated = await Parser(second, model).parse(reply_id)
            assert repeated.skipped
            assert model.calls == 1
            assert cached.price_white == Decimal("180" if manual else "250")

        async with factory() as check:
            saved = await ReplyRepository(check).reply(reply_id)
            donor = (await check.scalars(select(DonorModel))).one()
            if manual:
                assert saved.reviewed_by == "operator"
                assert saved.price_white == Decimal("180")
                assert saved.model_parse is None
                assert donor.last_price is None
            else:
                assert saved.model_parse == model.answer.snapshot()
                assert donor.last_price == Decimal("250")


@pytest.mark.asyncio
async def test_stalled_worker_loses_claim_before_model(monkeypatch: pytest.MonkeyPatch) -> None:
    model = CountingModel()
    model.resume.set()
    stalled = asyncio.Event()
    original = pipeline.parse_input

    async with committed_sessions() as factory:
        async with factory() as first, factory() as second:
            reply_id = await _reply(first)
            await first.execute(text("SET LOCAL idle_in_transaction_session_timeout = '1s'"))

            async def pause_first(
                session: AsyncSession, reply: ReplyModel, *, now: datetime | None = None
            ) -> Incoming:
                if session is first:
                    stalled.set()
                    await asyncio.Event().wait()
                return await original(session, reply, now=now)

            monkeypatch.setattr(pipeline, "parse_input", pause_first)
            task = asyncio.create_task(Parser(first, model).parse(reply_id))
            try:
                async with asyncio.timeout(6):
                    await stalled.wait()
                    busy = await Parser(second, model).parse(reply_id)
                    assert busy.skipped
                    assert model.calls == 0
                    await second.commit()
                    # Первая задача остаётся остановленной. Срок снимает сама база.
                    while True:
                        await asyncio.sleep(0.1)
                        resumed = await Parser(second, model).parse(reply_id)
                        await second.commit()
                        if not resumed.skipped:
                            break
                    assert not task.done()
                    assert resumed.stored_price
                    assert model.calls == 1
            finally:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
                await first.invalidate()

        async with factory() as check:
            saved = await ReplyRepository(check).reply(reply_id)
            assert saved.model_parse == model.answer.snapshot()
            assert saved.price_white == Decimal("250")
            assert not await ReplyRepository(check).parse_never_ran(saved)
