"""Письма лиду без человека по старому хвосту: `outreach lead-letters` (03.12.2026).

Проход вида ответа паркует только свежие ответы. Ответ старше — хвост, ждавший человека до включения
писем, — берёт команда: предпросмотр говорит, какое письмо встанет и когда, и ничего не пишет;
`--write` паркует теми же проверками, что у прохода, кроме свежести. Вид — из снимка прохода, модель
команда не зовёт. Выключенный рубильник не паркует и здесь.
"""

from __future__ import annotations

import argparse
import logging
from collections.abc import Awaitable, Callable
from datetime import timedelta

import pytest
from backend.cli import lead_letters as command
from backend.config import lead_letters as lead_letters_cfg
from backend.features.core.domain import ReplyDecision
from backend.features.core.models.outreach import ReplyModel
from backend.features.replies import reply_kind_pass
from backend.features.replies.lead_decision import MODEL_BY
from backend.features.replies.lead_park import Kind, State
from backend.features.replies.repository import LeadError, ReplyRepository
from sqlalchemy.ext.asyncio import AsyncSession
from tests.test_lead_handoff import hook
from tests.test_lead_letter_send import LATER_TEXT, THEIR_PRICE
from tests.test_lead_park_pass import PERSON, answered, fresh, kind_pass, rows, switched_on
from tests.test_letters_advertisers import NOW

__all__ = ["hook", "switched_on"]  # фикстуры — отсюда их видит pytest

#: Проход прочитал ответ позже срока свежести: сам он лид не паркует.
STALE_PASS = NOW + timedelta(hours=lead_letters_cfg.DEFAULT_FRESH_HOURS + 1)


def test_the_command_and_its_arguments() -> None:
    parser = argparse.ArgumentParser()
    command.add_parser(parser.add_subparsers(dest="command"))
    look = parser.parse_args(["lead-letters"])
    write = parser.parse_args(["lead-letters", "--write", "--threads", "12, 15"])

    assert (look.write, look.all, look.threads) == (False, False, "")
    assert (write.write, command._threads(write.threads)) == (True, [12, 15])
    assert set(command.KIND_WORDS) == {kind.value for kind in reply_kind_pass.PARKS}


async def test_write_without_threads_is_refused() -> None:
    args = argparse.Namespace(write=True, threads="", all=False, limit=command.PREVIEW_LIMIT)

    assert await command.cmd_lead_letters(args) == command.EXIT_MISUSED


async def _tail(session: AsyncSession, text: str) -> None:
    """Ответ пришёл в NOW, проход прочитал его позже срока свежести и не припарковал."""
    reply = await answered(session, text)
    passed = await kind_pass(session, now=STALE_PASS)
    assert (passed.read, passed.parked) == (1, 0)
    reply = await fresh(session, reply)
    assert reply.model_parse is not None
    assert reply.model_parse["letter_held"] == reply_kind_pass.STALE.format(
        hours=lead_letters_cfg.DEFAULT_FRESH_HOURS
    )


@pytest.mark.usefixtures("switched_on")
class TestTheOldTail:
    async def test_the_preview_finds_a_clarification_and_writes_nothing(
        self, session: AsyncSession
    ) -> None:
        await _tail(session, THEIR_PRICE)

        found = await command.waiting(session)
        looks = [await command.look(session, one, STALE_PASS) for one in found]

        assert [(one.kind, one.why) for one in looks] == [(Kind.CLARIFY, None)]
        assert command.when(looks[0], STALE_PASS).startswith("уйдёт ближайшим проходом")
        assert await rows(session) == []
        assert found[0].reply.reviewed_at is None

    async def test_the_command_prints_the_preview_then_parks_the_named_thread(
        self,
        session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Команда целиком, как её видит человек: предпросмотр — письмо, когда уйдёт, и готовая
        строка для `--write`; запись по названной переписке — итог."""

        async def here(work: Callable[[AsyncSession], Awaitable[int]]) -> int:
            return await work(session)

        monkeypatch.setattr(command, "in_session", here)
        preview = argparse.Namespace(
            write=False, threads="", all=False, limit=command.PREVIEW_LIMIT
        )

        assert await command.cmd_lead_letters(preview) == command.EXIT_OK
        assert "«позже» нет" in capsys.readouterr().out

        await _tail(session, THEIR_PRICE)
        [found] = await command.waiting(session)

        assert await command.cmd_lead_letters(preview) == command.EXIT_OK
        said = capsys.readouterr().out
        assert f"Переписка №{found.thread_id} · {found.host} · ответ №{found.reply.id}" in said
        assert "— их прайс" in said
        assert "→ уточнение: уйдёт ближайшим проходом писем" in said
        assert "письмо встанет: 1 (уточнений 1, таймеров 0). Ничего не записано." in said
        assert f"outreach lead-letters --write --threads {found.thread_id}" in said
        assert await rows(session) == []

        named = argparse.Namespace(
            write=True, threads=str(found.thread_id), all=False, limit=command.PREVIEW_LIMIT
        )
        assert await command.cmd_lead_letters(named) == command.EXIT_OK
        assert "Припарковано: 1 из 1." in capsys.readouterr().out
        [row] = await rows(session)
        assert row.kind == Kind.CLARIFY

    async def test_write_parks_it_once(self, session: AsyncSession) -> None:
        await _tail(session, THEIR_PRICE)

        done = await command.write(session, await command.waiting(session), now=STALE_PASS)

        assert [parked for _, parked in done] == [True]
        [row] = await rows(session)
        assert (row.kind, row.state) == (Kind.CLARIFY, State.PENDING)
        reply = await fresh(session, done[0][0].found.reply)
        assert (reply.reviewed_by, reply.decision) == (MODEL_BY, ReplyDecision.CLARIFIED)
        assert reply.model_parse is not None
        assert (reply.model_parse["letter"], reply.model_parse["letter_by"]) == (
            "clarify",
            command.BY_COMMAND,
        )
        assert await command.waiting(session) == []

    async def test_an_old_later_gets_its_reminder_as_soon_as_it_is_due(
        self, session: AsyncSession
    ) -> None:
        await _tail(session, LATER_TEXT)
        later = NOW + timedelta(days=lead_letters_cfg.DEFAULT_TIMER_DAYS + 1)

        [seen] = [await command.look(session, one, later) for one in await command.waiting(session)]

        assert seen.kind is Kind.TIMER
        assert command.when(seen, later).startswith("срок таймера прошёл")
        assert command.when(seen, STALE_PASS).startswith("напоминание — ")

    async def test_a_switched_off_letter_is_not_parked_here_either(
        self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await _tail(session, THEIR_PRICE)
        monkeypatch.setattr(lead_letters_cfg, "CLARIFY_ENABLED", False)

        done = await command.write(session, await command.waiting(session), now=STALE_PASS)

        assert [(seen.why, parked) for seen, parked in done] == [
            (reply_kind_pass.SWITCHED_OFF, False)
        ]
        assert await rows(session) == []

    async def test_a_lead_a_human_took_after_the_search_is_not_parked(
        self, session: AsyncSession
    ) -> None:
        """Человек взял лид после того, как команда нашла ответ: проверка переписки не паркует."""
        await _tail(session, THEIR_PRICE)
        found = await command.waiting(session)
        reply = found[0].reply
        reply.reviewed_by, reply.reviewed_at = PERSON, STALE_PASS
        await session.commit()

        [(seen, parked)] = await command.write(session, found, now=STALE_PASS)

        assert (seen.kind, parked) == (None, False)
        assert seen.why is not None
        assert seen.why.startswith(f"лид уже в работе: взял {PERSON}")
        assert await rows(session) == []
        reply = await fresh(session, reply)
        assert reply.reviewed_by == PERSON
        assert reply.model_parse is not None
        assert "letter_by" not in reply.model_parse

    async def test_an_answer_decided_between_the_check_and_the_parking_is_not_parked(
        self,
        session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Человек решил ответ в миг между проверкой и парковкой: отказывает проверка кнопок
        (`open_lead`) — ответ остаётся у человека, и строка об этом — в журнале."""
        await _tail(session, THEIR_PRICE)
        words = "Лид по ответу уже в работе"

        async def decided(_repository: object, _reply: ReplyModel) -> None:
            raise LeadError(words)

        monkeypatch.setattr(ReplyRepository, "open_lead", decided)

        with caplog.at_level(logging.INFO, logger=command.__name__):
            done = await command.write(session, await command.waiting(session), now=STALE_PASS)

        assert [(seen.why, parked) for seen, parked in done] == [(words, False)]
        assert await rows(session) == []
        assert "решили, пока команда смотрела" in caplog.text
