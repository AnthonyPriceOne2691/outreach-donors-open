"""Действующий суточный предел добивок в строках панели лимитов."""

from __future__ import annotations

import logging
from dataclasses import replace
from importlib import import_module

import pytest
from backend.api.settings import limit_panel
from backend.config import outreach as cfg
from backend.features.core import box_rules, stages
from backend.features.core.domain import Stage
from backend.features.core.limit_rows import LimitRow
from backend.features.ops import limit_mail
from backend.features.ops.limit_fields import BLANK
from sqlalchemy.ext.asyncio import AsyncSession

SALES = "sales.mail.followup"
DONORS = "outreach.donors.mail.followup"
ADVERTISERS = "outreach.advertisers.mail.followup"
SHARED = ".env OUTREACH_FOLLOWUP_PER_SENDER_PER_HOUR, OUTREACH_FOLLOWUP_PER_SENDER_PER_DAY"
OWN = (
    ".env OUTREACH_FOLLOWUP_PER_SENDER_PER_HOUR, "
    "политика этапа MailPolicy.followup_per_sender_per_day"
)


@pytest.fixture(autouse=True)
def _limits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cfg, "FOLLOWUP_PER_SENDER_PER_DAY", 17)
    monkeypatch.setattr(cfg, "FOLLOWUP_PER_SENDER_PER_HOUR", 4)


def test_stages_reexports_mail_policy() -> None:
    """Старые импорты возвращают тот же класс и тот же экземпляр общей политики."""
    policy = import_module("backend.features.core.mail_policy")
    assert stages.MailPolicy is policy.MailPolicy
    assert stages.CURRENT is policy.CURRENT
    assert isinstance(stages.CURRENT, stages.MailPolicy)
    assert stages.SoftSignals is box_rules.SoftSignals
    assert callable(stages.mail_policy)


def _previous(key: str) -> LimitRow:
    """Прежняя строка панели на пустой тестовой базе."""
    return replace(
        BLANK,
        key=key,
        task="Продажи" if key == SALES else "Аутрич",
        service="Почта",
        action="Добивки с ящика",
        scope="один ящик",
        unit="писем",
        per_session=4,
        session_hours=1,
        per_day=17,
        used_day=0,
        cost_note="Платят тарифом почтовой платформы, а не за письмо",
        now=(
            "В лимит первых писем не входят: свой час и свои сутки. "
            "Сверх суточного потолка добивка ждёт завтра. "
            "Выбрано — самый занятый ящик. Не меняется: это репутация доменов"
        ),
        source=SHARED,
    )


async def _followups(session: AsyncSession) -> dict[str, LimitRow]:
    rows = await limit_mail.rows(session)
    found = [row for row in rows if row.action == "Добивки с ящика"]
    assert [row.key for row in found] == [SALES, DONORS, ADVERTISERS]
    return {row.key: row for row in found}


@pytest.mark.parametrize("cap", [3, 0, 17])
async def test_sales_daily_cap_only_changes_its_own_row(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, cap: int
) -> None:
    sales = stages.MailPolicy(followup_per_sender_per_day=cap)
    original = stages.mail_policy

    async def policy(session: AsyncSession, stage: Stage, what: str) -> stages.MailPolicy:
        if stage is Stage.SALES:
            return sales
        return await original(session, stage, what)

    monkeypatch.setattr(stages, "mail_policy", policy)
    found = await _followups(session)
    assert found[SALES] == replace(_previous(SALES), per_day=cap, source=OWN)
    assert found[DONORS] == _previous(DONORS)
    assert found[ADVERTISERS] == _previous(ADVERTISERS)
    visible = limit_panel.visible(list(found.values()), [Stage.DONORS, Stage.ADVERTISERS])
    assert visible == [_previous(DONORS), _previous(ADVERTISERS)]

    sales = replace(sales, followup_per_sender_per_day=None)
    restored = await _followups(session)
    assert restored == {key: _previous(key) for key in (SALES, DONORS, ADVERTISERS)}


@pytest.mark.parametrize("gap", [None, 0, 10])
async def test_inherited_cap_preserves_previous_rows(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, gap: int | None
) -> None:
    async def policy(session: AsyncSession, stage: Stage, what: str) -> stages.MailPolicy:
        return stages.MailPolicy(followup_gap_min=gap)

    monkeypatch.setattr(stages, "mail_policy", policy)
    found = await _followups(session)
    assert found == {key: _previous(key) for key in (SALES, DONORS, ADVERTISERS)}


async def test_unavailable_policy_leaves_other_stages_visible(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    log_name = "backend.features.ops.mail_caps"
    caplog.set_level(logging.WARNING, logger=log_name)
    original = stages.mail_policy

    async def policy(session: AsyncSession, stage: Stage, what: str) -> stages.MailPolicy:
        if stage is Stage.SALES:
            raise stages.SalesNotConnectedError(what, "ошибка чтения политики")
        return await original(session, stage, what)

    monkeypatch.setattr(stages, "mail_policy", policy)
    found = await _followups(session)
    assert found[SALES].per_day is None
    assert found[SALES].per_session == 4
    expected_source = ".env OUTREACH_FOLLOWUP_PER_SENDER_PER_HOUR, политика этапа недоступна"
    assert found[SALES].source == expected_source
    assert "Суточный предел неизвестен" in (found[SALES].now or "")
    assert "политика этапа недоступна" in (found[SALES].now or "")
    assert "ошибка чтения политики" not in (found[SALES].now or "")
    assert found[DONORS] == _previous(DONORS)
    assert found[ADVERTISERS] == _previous(ADVERTISERS)
    [warning] = [record for record in caplog.records if record.name == log_name]
    assert warning.levelno == logging.WARNING
    assert warning.__dict__["stage"] == Stage.SALES.value
    assert "политика этапа недоступна" in warning.getMessage()
    assert "ошибка чтения политики" not in warning.getMessage()
