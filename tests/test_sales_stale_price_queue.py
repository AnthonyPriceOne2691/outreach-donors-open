"""№2575. Цена первого письма в расчёте автосборки и на экране очереди."""

from __future__ import annotations

import pytest
from backend.config import sales as sales_cfg
from backend.features.core.models.outreach import MessageModel
from backend.features.letters.sending import NotReadyError
from backend.features.sales import (
    auto_lines,
    autobuild,
    autosend,
    chain,
    chain_text,
    letter_price,
    mail,
    queue,
    sender,
)
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from tests import test_sales_resume_replay as replay
from tests import test_sales_resume_rows as sample
from tests import test_sales_send_world as w
from tests.test_sales_autobuild import _AutoJobs


async def test_stale_price_creates_shortage_and_refreshes_same_letter(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = await w.world(session, monkeypatch)
    world.sales_box.daily_cap = 1
    monkeypatch.setattr(sales_cfg, "AUTOBUILD", True)
    jobs = _AutoJobs()
    number, original = await replay._priced_first(session, world)
    before = await autobuild.plan(session, jobs, now=w.NOW)
    assert (before.need, before.have, before.short) == (1, 1, 0)

    await replay._price(session, 35)
    found = await autobuild.plan(session, jobs, now=w.NOW)
    assert (found.need, found.have, found.short) == (1, 0, 1)
    assert found.stale_price == 1
    assert found.hypothesis_id == world.hypothesis_id
    counted = await autobuild.queued(session)
    assert counted.ready == frozenset()
    assert counted.redo == counted.stale_price == {number}
    assert counted.stale == {world.hypothesis_id}
    line = await auto_lines.autobuild_line(session, jobs, w.NOW)
    assert "готово 0 из 1" in line.short
    assert "не хватает 1" in line.line
    assert "старая цена" in line.line
    assert "старая цена" in line.short
    assert jobs.enqueued == []
    message = await session.get(MessageModel, number)
    assert message is not None
    assert message.body == original

    scheduled = await autobuild.run(session, jobs, now=w.NOW)
    assert scheduled.limit == 1
    [(args, _)] = jobs.enqueued
    assert args[1:] == (world.hypothesis_id, 1)
    report = await queue.build(
        session, w.CorridorRewriter(), hypothesis_id=world.hypothesis_id, limit=1
    )
    assert (report.prepared, report.refreshed) == (0, 1)
    statement = select(MessageModel).where(MessageModel.campaign_id == report.campaign_id)
    [updated] = await session.scalars(statement.execution_options(populate_existing=True))
    assert updated.id == number
    assert updated.body is not None
    assert "$35" in updated.body
    assert "$25" not in updated.body
    await mail.check(session, updated)
    after = await autobuild.plan(session, jobs, now=w.NOW)
    assert (after.have, after.short, after.stale_price) == (1, 0, 0)


@pytest.mark.parametrize(
    ("subject_price", "body_price", "template_price", "stale"),
    [
        pytest.param("$25", "$35", "$35", True, id="swapped"),
        pytest.param("$35", "$25", "$35", False, id="unchanged"),
        pytest.param("$25", "$25", "$35", True, id="subject-only"),
        pytest.param("$25", "25", "$35", True, id="stale-subject-uncertain-body"),
        pytest.param("", "$25", "", False, id="no-subject-price"),
        pytest.param("", "$35", "", True, id="body-only"),
    ],
)
async def test_first_letter_prices_by_field(
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    subject_price: str,
    body_price: str,
    template_price: str,
    stale: bool,
) -> None:
    """№2705. Цена каждого поля должна соответствовать тому же полю шаблона."""
    world = await w.world(session, monkeypatch)
    number, original = await replay._priced_first(session, world)
    message = await session.get(MessageModel, number)
    assert message is not None
    assert message.subject is not None
    assert "$25" in original
    current = await chain.of_set(session, None, "en")
    first = current.steps[1]
    assert first.subject is not None
    assert "$25" in first.body
    template = chain_text.step_template(
        step=1,
        language="en",
        subject=f"{first.subject} {template_price}".strip(),
        body=first.body,
    )
    await chain.save(session, template, hypothesis_id=None, author="тест", author_id=None)
    message.subject = f"{message.subject} {subject_price}".strip()
    message.body = original.replace("$25", body_price)
    if body_price == "25":
        # №2835. Сумма без валюты не отменяет подтверждённое расхождение в теме.
        assert letter_price.matches(subject_price, template_price) is False
        assert letter_price.matches(message.body, first.body) is None
    await session.flush()

    counted = await autobuild.queued(session)
    if stale:
        assert counted.ready == frozenset()
        assert counted.redo == counted.stale_price == {number}
        assert counted.stale == {world.hypothesis_id}
        with pytest.raises(NotReadyError, match="старая цена"):
            await mail.check(session, message)
    else:
        assert counted.ready == {number}
        assert not counted.redo
        assert not counted.stale_price
        await mail.check(session, message)


async def test_uncertain_price_follows_send_check(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = await w.world(session, monkeypatch)
    number, _ = await replay._priced_first(session, world)
    template = chain_text.step_template(
        step=1,
        language="en",
        subject=w.SUBJECT,
        body=w.FIRST_BODY,
    )
    await chain.save(session, template, hypothesis_id=None, author="тест", author_id=None)
    await session.flush()
    message = await session.get(MessageModel, number)
    assert message is not None
    await mail.check(session, message)
    counted = await autobuild.queued(session)
    assert counted.ready == {number}
    assert not counted.redo
    assert not counted.stale_price


@pytest.mark.parametrize("enabled", [True, False])
async def test_window_explains_stale_price_and_rebuild_action(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, enabled: bool
) -> None:
    world = await w.world(session, monkeypatch)
    replay._settings(monkeypatch)
    monkeypatch.setattr(sales_cfg, "AUTOBUILD", enabled)
    number, _ = await replay._priced_first(session, world)
    await replay._price(session, 35)
    seen = await autosend.facts(session, sample.NOW)
    assert seen.waiting.ids == (number,)
    assert not (await autobuild.queued(session)).ready
    reason = await auto_lines.none_goes(session, seen)
    assert reason is not None
    assert "старая цена" in reason
    action = auto_lines.BY_AUTOBUILD if enabled else auto_lines.BY_BUTTON
    assert reason == f"{auto_lines.STALE_PRICE}: {action}"

    await replay._price(session, 25)
    assert await auto_lines.none_goes(session, seen) is None
    await w.settings(session, signature="Mira Testova\nA renamed made-up agency")
    changed = await autobuild.queued(session)
    assert changed.redo == {number}
    assert not changed.stale_price
    signature_reason = await auto_lines.none_goes(session, seen)
    assert signature_reason == f"{auto_lines.STALE}: {action}"
    assert "старая цена" not in signature_reason


async def test_reply_link_excludes_price_check_like_sending(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = await w.world(session, monkeypatch)
    number, _ = await replay._priced_first(session, world)
    await replay._price(session, 35)
    message = await session.get(MessageModel, number)
    assert message is not None
    dialog = await mail.linked(session, message.thread_id)
    assert dialog is not None
    signer = (await sender.read(session)).in_language(dialog.link.language)
    assert await autobuild.old_price(
        session, {}, message, dialog.lead, dialog.host, dialog.link, signer
    )
    # Проверяем признак ответа на отдельном объекте без записи фиктивной связи в базу.
    reply = MessageModel(
        step=message.step,
        subject=message.subject,
        body=message.body,
        answers_reply_id=1,
    )
    await letter_price.check_first(session, reply, signer, dialog.link, dialog.lead, dialog.host)
    chains: dict[tuple[int | None, str], chain.Chain] = {}
    stale = await autobuild.old_price(
        session, chains, reply, dialog.lead, dialog.host, dialog.link, signer
    )
    assert stale is False
    assert chains == {}
