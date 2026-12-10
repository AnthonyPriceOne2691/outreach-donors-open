"""Проход вида ответа рекламодателя — проводка (`workers/reply_kind_jobs.py`, 01.12.2026).

Проверяется: выключенный рубильник — ни базы, ни модели; ждущих ответов нет — клиента модели
проход не собирает; ждущие есть — проход идёт своей сессией, клиент модели один на проход, итог —
строкой журнала, движок закрывается. Проход работает в транзакции теста; модель — подставная
(`tests/test_advertiser_reply.Model`), правила прохода — в `tests/test_reply_kind_pass.py`.
"""

from __future__ import annotations

import logging

import pytest
from backend.config import reply_kind as reply_kind_cfg
from backend.features.core.domain import ReplyDecision
from backend.features.replies import lead_refusal
from backend.features.replies.advertiser_reply import ReplyKindClient
from backend.workers import reply_kind_jobs
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from tests.test_advertiser_reply import Model
from tests.test_lead_handoff import hook
from tests.test_lead_refusal import _two_answers
from tests.test_reply_kind_pass import _by_text, _fresh

__all__ = ["hook"]  # фикстура — отсюда её видит pytest


class _Engine:
    """Движок прохода: в тесте его заменяет соединение теста, проверяется только закрытие."""

    def __init__(self) -> None:
        self.disposed = False

    async def dispose(self) -> None:
        self.disposed = True


@pytest.fixture
def engine(monkeypatch: pytest.MonkeyPatch, session: AsyncSession) -> _Engine:
    """Рубильник включён; своя сессия прохода — на соединении теста."""
    stub = _Engine()
    monkeypatch.setattr(reply_kind_cfg, "ENABLED", True)
    monkeypatch.setattr(reply_kind_jobs, "create_async_engine", lambda _dsn: stub)
    monkeypatch.setattr(
        reply_kind_jobs,
        "async_sessionmaker",
        lambda _engine, **_kw: async_sessionmaker(bind=session.bind, expire_on_commit=False),
    )
    return stub


def _model(monkeypatch: pytest.MonkeyPatch, model: Model) -> list[ReplyKindClient]:
    """Клиент модели прохода — подставной; в списке — каждый собранный."""
    built: list[ReplyKindClient] = []

    def build() -> ReplyKindClient:
        client = model.client()
        built.append(client)
        return client

    monkeypatch.setattr(reply_kind_jobs, "ReplyKindClient", build)
    return built


async def test_a_switched_off_pass_touches_neither_the_base_nor_the_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(reply_kind_cfg, "ENABLED", False)

    def no_base(_dsn: str) -> None:
        raise AssertionError("проход при выключенном рубильнике пошёл в базу")

    monkeypatch.setattr(reply_kind_jobs, "create_async_engine", no_base)
    built = _model(monkeypatch, Model(_by_text))

    await reply_kind_jobs.run_pass()

    assert built == []


async def test_without_waiting_replies_no_model_client_is_built(
    engine: _Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    built = _model(monkeypatch, Model(_by_text))

    await reply_kind_jobs.run_pass()

    assert built == []
    assert engine.disposed is True


@pytest.mark.usefixtures("filled_legal", "hook")
async def test_waiting_replies_go_to_the_model_and_the_result_is_logged(
    engine: _Engine,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    first, second = await _two_answers(session, monkeypatch)
    model = Model(_by_text)
    built = _model(monkeypatch, model)

    with caplog.at_level(logging.INFO, logger=reply_kind_jobs.__name__):
        await reply_kind_jobs.run_pass()

    assert len(built) == 1
    assert len(model.seen) == 2
    first, second = await _fresh(session, first, second)
    assert second.decision == ReplyDecision.REFUSED
    assert second.reviewed_by == lead_refusal.MODEL_BY
    assert (
        "вид ответа: прочитано 2, пустых 0, в отказ 1, отказ не поставлен 0, припарковано 0, "
        "в Kommo без человека 0, спросить снова 0" in caplog.text
    )
    assert engine.disposed is True
