"""Автосборка восполняет очередь, когда для письма неизвестен пояс получателя.

Сборка работает с тестовой базой, подставными очередью задач и писателем. Отправки нет.
"""

from __future__ import annotations

import pytest
from backend.config import sales as sales_cfg
from backend.features.core.models.outreach import MessageModel
from backend.features.core.window import NO_ZONE
from backend.features.sales import auto_lines, autobuild, geo, queue
from backend.features.sales.models import SalesThreadModel
from backend.features.sales.queue_jobs import QUEUE_JOB
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from tests import test_sales_send_world as w
from tests.test_sales_autobuild import _AutoJobs


@pytest.fixture
async def world(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> w.World:
    found = await w.world(session, monkeypatch)
    monkeypatch.setattr(sales_cfg, "AUTOBUILD", True)
    found.sales_box.daily_cap = 1
    await session.flush()
    return found


async def _build_one(session: AsyncSession, hypothesis_id: int) -> None:
    report = await queue.build(session, w.CorridorRewriter(), hypothesis_id=hypothesis_id, limit=1)
    assert (report.prepared, report.refreshed) == (1, 0)


async def _letters(session: AsyncSession) -> dict[int, int]:
    """Номер лида → номер его письма в тестовой очереди."""
    rows = await session.execute(
        select(SalesThreadModel.lead_id, MessageModel.id).join(
            MessageModel, MessageModel.thread_id == SalesThreadModel.thread_id
        )
    )
    return {lead_id: message_id for lead_id, message_id in rows.tuples()}


async def test_zoneless_first_letter_leaves_room_to_build_for_the_next_lead(
    session: AsyncSession, world: w.World
) -> None:
    first = await w.lead(
        session, world.hypothesis_id, "jane@acme.example.test", timezone=None, country=None
    )
    second = await w.lead(
        session, world.hypothesis_id, "olga@beta.example.test", timezone=None, country="de"
    )
    await _build_one(session, world.hypothesis_id)
    before = await _letters(session)
    assert set(before) == {first.id}
    jobs = _AutoJobs()

    planned = await autobuild.run(session, jobs, now=w.NOW)

    assert (planned.need, planned.have, planned.short, planned.limit) == (1, 0, 1, 1)
    assert planned.hypothesis_id == world.hypothesis_id
    [(args, _)] = jobs.enqueued
    assert args == (QUEUE_JOB, world.hypothesis_id, 1)
    await _build_one(session, world.hypothesis_id)
    after = await _letters(session)
    assert set(after) == {first.id, second.id}
    assert after[first.id] == before[first.id]
    counted = await autobuild.queued(session)
    assert counted.ready == {after[second.id]}
    assert counted.zoneless == {after[first.id]}
    assert not counted.held and not counted.redo and not counted.stale
    enough = await autobuild.plan(session, jobs, now=w.NOW)
    assert (enough.have, enough.short, enough.zoneless) == (1, 0, 1)


async def test_existing_letter_becomes_ready_when_its_country_zone_is_known(
    session: AsyncSession, world: w.World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Восстановление определения пояса страны не меняет поля лида или текст письма."""
    lead = await w.lead(
        session, world.hypothesis_id, "jane@acme.example.test", timezone=None, country="de"
    )
    await _build_one(session, world.hypothesis_id)
    message_id = (await _letters(session))[lead.id]
    jobs = _AutoJobs()
    with monkeypatch.context() as missing:
        missing.setattr(geo, "timezone_for", lambda country: None)
        waiting = await autobuild.queued(session)
        assert not waiting.ready
        assert waiting.zoneless == {message_id}

    restored = await autobuild.queued(session)
    assert restored.ready == {message_id}
    assert not restored.zoneless
    planned = await autobuild.run(session, jobs, now=w.NOW)
    assert (planned.have, planned.short, planned.hypothesis_id) == (1, 0, None)
    assert jobs.enqueued == []
    line = await auto_lines.autobuild_line(session, jobs, w.NOW)
    assert "хватает" in line.short
    assert "пояс получателя неизвестен" not in line.short
    assert NO_ZONE not in line.line


async def test_all_letters_without_zones_explain_the_shortage_on_screen(
    session: AsyncSession, world: w.World
) -> None:
    await w.lead(
        session, world.hypothesis_id, "jane@acme.example.test", timezone=None, country=None
    )
    await w.lead(
        session, world.hypothesis_id, "olga@beta.example.test", timezone=None, country=None
    )
    report = await queue.build(session, w.CorridorRewriter(), hypothesis_id=world.hypothesis_id, limit=2)
    assert report.prepared == 2
    jobs = _AutoJobs()

    planned = await autobuild.run(session, jobs, now=w.NOW)
    line = await auto_lines.autobuild_line(session, jobs, w.NOW)

    assert (planned.need, planned.have, planned.short) == (1, 0, 1)
    assert planned.zoneless == 2
    assert planned.hypothesis_id is None
    assert jobs.enqueued == []
    assert line.enabled
    assert "готово 0 из 1 письма" in line.short.replace("1 письмо", "1 письма")
    assert "пояс получателя неизвестен — 2 письма" in line.short
    assert NO_ZONE in line.line
    assert "вне счёта готовых — 2 письма" in line.line
