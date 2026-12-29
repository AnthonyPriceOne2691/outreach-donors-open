"""№2883. При ошибке JSON журнал сохраняет диагностику без текста ответа модели."""

from __future__ import annotations

import logging

import pytest
from backend.features.agent.stages import SkipKind, VerdictKind
from backend.features.sales.agent import brief, judge, parts, situation
from sqlalchemy.ext.asyncio import AsyncSession
from tests.test_sales_agent_brief import world
from tests.test_sales_agent_judge import FINE, check
from tests.test_sales_agent_situation import TOKENS, Plug, llm, talk

__all__ = ["llm"]

QUOTE = "Бирюзовый маяк ожидает смету"
PHONE = "+1-202-555-0147"
ADDRESS = "lighthouse@example.test"
BROKEN = f"{QUOTE}. {PHONE} {ADDRESS} " + "я" * 220


def _check_log(caplog: pytest.LogCaptureFixture, operation: str, count: int) -> None:
    records = [
        record
        for record in caplog.records
        if record.name in {situation.__name__, judge.__name__}
    ]
    for record in records:
        for marker in (QUOTE, PHONE, ADDRESS):
            assert marker not in record.getMessage()
            assert marker not in repr(vars(record))
    failures = [r for r in records if vars(r).get("failure") == "invalid_json"]
    assert len(failures) == count
    for record in failures:
        assert record.levelno == logging.WARNING
        assert vars(record)["operation"] == operation
        assert vars(record)["response_length"] == len(BROKEN)
        assert "content" not in vars(record)
        assert record.exc_info is None


async def test_broken_situation_is_private_and_goes_to_human(
    session: AsyncSession, llm: Plug, caplog: pytest.LogCaptureFixture
) -> None:
    await world(session)
    model = llm(situation=[BROKEN])
    with caplog.at_level(logging.INFO, logger=situation.__name__):
        found = await brief.brief(session, talk((False, "Сколько стоит аудит?")))

    assert len(model.sent["situation"]) == 1
    assert found.meta["situation"] == "parse_failed"
    assert found.skip is not None
    assert found.skip.kind is SkipKind.HUMAN
    assert found.skip.reason == "агент не понял письмо: ответ модели не JSON"
    assert found.facts == ()
    _check_log(caplog, parts.SITUATION_OPERATION, 1)


async def test_broken_judge_retries_without_logging_content(
    llm: Plug, caplog: pytest.LogCaptureFixture
) -> None:
    model = llm(judge=[BROKEN, FINE])
    with caplog.at_level(logging.INFO, logger=judge.__name__):
        verdict = await judge.guard(check())

    assert len(model.sent["judge"]) == 2
    assert verdict.kind is VerdictKind.ALLOW
    assert verdict.tokens == 2 * TOKENS
    _check_log(caplog, parts.JUDGE_OPERATION, 1)


async def test_two_broken_judge_answers_escalate_without_logging_content(
    llm: Plug, caplog: pytest.LogCaptureFixture
) -> None:
    model = llm(judge=[BROKEN, BROKEN])
    with caplog.at_level(logging.INFO, logger=judge.__name__):
        verdict = await judge.guard(check())

    assert len(model.sent["judge"]) == 2
    assert verdict.kind is VerdictKind.ESCALATE
    assert verdict.tokens == 2 * TOKENS
    assert verdict.reasons == ("судья-модель 2 раза ответила не по форме — черновик не проверен",)
    _check_log(caplog, parts.JUDGE_OPERATION, 2)
