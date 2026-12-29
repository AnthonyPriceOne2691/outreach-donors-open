"""Учёт Hunter при откате контакта, пересечении проверок и бесплатном ответе."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest
from backend.config import sales as sales_cfg
from backend.features.contacts.address_check import Checker, Kind
from backend.features.contacts.collected import Collected
from backend.features.contacts.mx import MailRoute
from backend.features.contacts.provider import ContactProvider, ProviderDomainRefusedError
from backend.features.contacts.provider_step import ProviderStep
from backend.features.contacts.step_counters import StepCounters
from backend.features.contacts.verifier import Verdict
from backend.features.core.domain import Stage
from backend.features.core.models.donor import ContactModel
from backend.features.core.models.ops import UsageRecordModel
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession
from tests.committed_db import committed_sessions
from tests.conftest import make_donor

HOST = "credit.example.test"
EMAIL = f"editor@{HOST}"


class Hunter:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def verify(self, email: str) -> Verdict:
        self.calls.append(email)
        self.entered.set()
        await asyncio.wait_for(self.release.wait(), timeout=30)
        return Verdict("valid", 93)


async def _seed(session: AsyncSession) -> int:
    await make_donor(session, HOST, email=EMAIL)
    contact_id = await session.scalar(select(ContactModel.id).where(ContactModel.email == EMAIL))
    assert contact_id is not None
    await session.commit()
    return contact_id


async def _assert_one_charge(session: AsyncSession) -> None:
    rows = await session.execute(
        select(UsageRecordModel.units, UsageRecordModel.state, UsageRecordModel.stage).where(
            UsageRecordModel.operation == "contacts_verify"
        )
    )
    assert rows.all() == [(1, "fact", Stage.DONORS)]


async def test_charge_survives_contact_rollback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sales_cfg, "VERIFIER_MONTH_CAP", "1000")
    hunter = Hunter()
    hunter.release.set()
    async with committed_sessions() as factory:
        async with factory() as session:
            contact_id = await _seed(session)

            def reject_contact(*_args: object) -> None:
                if any(isinstance(row, ContactModel) for row in session.dirty):
                    raise RuntimeError("ошибка записи адреса")

            event.listen(session.sync_session, "before_flush", reject_contact)
            checker = Checker(session, hunter, stage=Stage.DONORS)
            with pytest.raises(RuntimeError, match="ошибка записи адреса"):
                await checker.check([contact_id])
            await session.rollback()
        async with factory() as observer:
            contact = await observer.get(ContactModel, contact_id)
            assert contact is not None
            assert contact.verified_at is None
            assert hunter.calls == [EMAIL]
            await _assert_one_charge(observer)


async def test_overlapping_checks_pay_once(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sales_cfg, "VERIFIER_MONTH_CAP", "1000")
    hunter = Hunter()
    async with committed_sessions() as factory:
        async with factory() as first, factory() as second:
            contact_id = await _seed(first)
            stale = await second.get(ContactModel, contact_id)
            assert stale is not None
            assert stale.verified_at is None
            one = Checker(first, hunter, stage=Stage.DONORS)
            two = Checker(second, hunter, stage=Stage.DONORS)
            connection = await second.connection()

            def second_started(*_args: object) -> None:
                hunter.release.set()

            event.listen(connection.sync_connection, "before_cursor_execute", second_started)
            async with asyncio.timeout(30):
                async with asyncio.TaskGroup() as group:
                    left = group.create_task(one.check([contact_id]))
                    await hunter.entered.wait()
                    right = group.create_task(two.check([contact_id]))
                assert left.result()[contact_id].kind is Kind.VALID
                assert right.result()[contact_id].kind is Kind.TRUSTED
            assert hunter.calls == [EMAIL]
        async with factory() as observer:
            await _assert_one_charge(observer)


async def test_free_domain_response_is_not_a_payment() -> None:
    hunter = Mock(spec=ContactProvider)
    hunter.find_emails = AsyncMock(side_effect=[ProviderDomainRefusedError("домен закрыт"), []])
    counters = StepCounters()
    step = ProviderStep(hunter, counters)
    collected = Mock(spec=Collected, route=MailRoute.MX)
    assert await step.run("free.example.test", collected) is None
    assert counters.paid == 0
    assert await step.run("paid.example.test", collected) is None
    assert hunter.find_emails.await_count == 2
    assert counters.provider_entered == 2
    assert counters.provider_refused == 0
    assert counters.paid == 1
