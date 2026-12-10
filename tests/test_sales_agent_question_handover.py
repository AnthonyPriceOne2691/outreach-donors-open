"""Лид задал вопрос, а ссылок менеджера нет — агент передаёт лида телемаркетологу, черновика нет.

Ход «вопрос» и «цена» зовёт на созвон или в Telegram (`moves.toml`). Пока в «Отправителе» нет ни
одной такой ссылки, ответить и позвать агенту нечем: раньше ответ ждал человека без текста, теперь
бриф пропускает письмо словами «агент понял: задал вопрос, ссылок менеджера нет», крючок этапа
ставит свою задачу передачи, и лид уходит тем же путём, что «хочет говорить» (`handoff.start`:
сделка в Kommo и сообщение в Telegram). Телемаркетолог видит причину строкой «Причина: …» в
сообщении и в примечании к сделке; у прочих передач строки нет — формат прежний. Ссылки появятся —
тот же ход снова пишет письмо. Возражение без ссылок — по-прежнему человеку: это не вопрос.

Шов агента — настоящий, модель ситуации и судьи — подставной HTTP, писатель — подставной, очередь —
список, Kommo — фикстура, Telegram — записывающий HTTP. База — настоящая; адреса выдуманные.
"""

from __future__ import annotations

import importlib
from functools import partial
from typing import Any

import httpx
import pytest
from backend.features.agent import drafting
from backend.features.agent.stages import SkipKind
from backend.features.core.domain import DraftStatus, Stage
from backend.features.outreach.threads import review_of
from backend.features.sales import handoff
from backend.features.sales import handoff_text as wording
from backend.features.sales.agent import brief, handover, moves
from backend.features.sales.handoff_text import WHY_KEY
from backend.features.sales.kommo import KommoFixture
from backend.features.sales.models import HandoffKommo, LeadStatus, SalesHandoffModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from tests.test_sales_agent_brief import OFFER, world
from tests.test_sales_agent_handover import ALLOW, Queue, asked, queue, reread
from tests.test_sales_agent_situation import Plug, llm, talk
from tests.test_sales_agent_stage import GOOD, Writer, sales_on
from tests.test_sales_handoff import DEAL, HEAD, NOW, Alerts, alerts, api, deps, http, sent
from tests.test_sales_reply_phones import _card
from tests.test_sales_switch import sales_switched_on
from tests.test_sales_telegram import GROUP, PERSONAL, Recorder

__all__ = [  # фикстуры — отсюда их видит pytest
    "alerts",
    "api",
    "http",
    "llm",
    "queue",
    "sales_on",
    "sales_switched_on",
]

INFORM = {"situation": "asks_info", "confidence": 0.9}
PRICE = {"situation": "asks_price", "confidence": 0.92, "tags": ["аудит"]}
OBJECTION = {"situation": "objection", "confidence": 0.88}
WHY = "задал вопрос, ссылок менеджера нет"
HANDED = f"агент понял: {WHY} — передан телемаркетологу"


# --- бриф: вопрос без ссылок — пропуск-передача, со ссылками — письмо ----------------------


@pytest.mark.parametrize(
    ("found", "move"), [(INFORM, "inform"), (PRICE, "price")], ids=["question", "price"]
)
async def test_question_without_links_is_a_handover_skip_not_a_human(
    session: AsyncSession, llm: Plug, found: dict[str, Any], move: str
) -> None:
    await world(session, links=False)
    model = llm(situation=[found])

    made = await brief.brief(session, talk((True, OFFER), (False, "Где посмотреть ваши работы?")))

    assert made.skip is not None
    assert (made.skip.kind, made.skip.reason) == (SkipKind.NO_REPLY, moves.QUESTION_SKIP)
    assert made.skip.reason.startswith(f"агент понял: {WHY}")
    assert (made.meta["move"], made.meta["lead"], made.meta["cta"], made.facts) == (
        move,
        True,
        None,
        (),
    )
    assert len(model.sent["situation"]) == 1, "писатель и судья не звались"


async def test_links_back_in_settings_make_the_same_question_a_letter_again(
    session: AsyncSession, llm: Plug
) -> None:
    """Ссылки менеджера появились — агент снова отвечает сам, без правки кода и таблицы."""
    await world(session, links=True)
    llm(situation=[INFORM])

    made = await brief.brief(session, talk((True, OFFER), (False, "Где посмотреть ваши работы?")))

    assert made.skip is None
    assert made.facts
    assert (made.meta["move"], made.meta["lead"], made.meta["cta"]) == ("inform", False, "call")


async def test_objection_without_links_still_waits_for_a_human(
    session: AsyncSession, llm: Plug
) -> None:
    """Возражение — не вопрос: таблица не велит передавать (`no_link_lead`), звать некуда —
    человеку со словами, что заполнить, как было."""
    await world(session, links=False)
    llm(situation=[OBJECTION])

    made = await brief.brief(session, talk((True, OFFER), (False, "У нас уже есть подрядчик.")))

    assert made.skip is not None
    assert made.skip.kind is SkipKind.HUMAN
    assert "ссылок нет" in made.skip.reason
    assert not moves.handed_over(made.skip.reason)
    assert made.meta["lead"] is False


# --- шов и крючок: своя задача передачи, писатель не звался --------------------------------


@pytest.mark.usefixtures("sales_on")
async def test_skip_is_stored_and_the_hook_queues_the_question_handover(
    session: AsyncSession, llm: Plug, queue: Queue
) -> None:
    dialog = await asked(session, links=False)
    llm(situation=[INFORM], judge=[ALLOW])
    writer = Writer(GOOD)

    outcome = await drafting.draft_answer(session, writer, dialog.reply.id)
    await session.commit()
    await drafting.announce(outcome)

    assert outcome.status is DraftStatus.SKIPPED, "черновика нет"
    assert writer.seen == [], "писатель не звался"
    assert outcome.notice is not None
    assert outcome.notice.reason == moves.QUESTION_SKIP
    [(path, args, options)] = queue.jobs
    assert (path, args) == (handover.QUESTION_JOB, (dialog.reply.id,))
    assert options["retry"] is not None, "сбой базы — повтор очереди"


def test_every_handover_skip_has_a_job_and_the_job_paths_resolve() -> None:
    """Причина пропуска, которая передаёт лида, без своей задачи молча не передала бы его; путь
    задачи строкой — его импортирует воркер."""
    assert set(handover.JOBS) == set(moves.HANDOVERS)
    for path in handover.JOBS.values():
        module, name = path.rsplit(".", 1)
        assert callable(getattr(importlib.import_module(module), name))


@pytest.mark.parametrize("reason", [moves.LEAD_SKIP, moves.QUESTION_SKIP])
def test_question_skip_is_a_handover_for_the_hook_replay_and_screen(reason: str) -> None:
    """Одно правило (`moves.handed_over`) у крючка, прогона версии и экрана калибровки."""
    assert moves.handed_over(reason)
    assert not moves.handed_over(None)
    assert not moves.handed_over("ход «inform» зовёт (call или telegram), а ссылок нет")


# --- задача: передача тем же путём, причина — в снимке ответа ------------------------------


async def test_question_job_hands_the_lead_over_and_notes_the_reason(
    session: AsyncSession,
) -> None:
    dialog = await asked(session, links=False)
    queued: list[int] = []
    start = partial(handoff.start, enqueue=queued.append, now=lambda: NOW)

    report = await handover.hand_over(
        session, dialog.reply.id, start=start, skip=moves.QUESTION_SKIP
    )

    row = await session.scalar(
        select(SalesHandoffModel).where(SalesHandoffModel.thread_id == dialog.thread.id)
    )
    assert row is not None, "передача заведена — той же строкой, что по виду ответа"
    assert queued == [row.id], "и её задача Kommo и Telegram поставлена"
    assert report == {"reply": dialog.reply.id, "waits": False, "reason": HANDED}
    reply = await reread(session, dialog.reply.id)
    snap = reply.model_parse or {}
    assert (snap["waits"], snap["reason"], snap[WHY_KEY]) == (False, HANDED, WHY)
    assert review_of(reply, Stage.SALES).waiting is False


async def test_refused_question_handover_waits_for_a_human_and_keeps_the_reason(
    session: AsyncSession,
) -> None:
    dialog = await asked(session, links=False)
    dialog.lead.status = LeadStatus.REJECTED  # лида у диалога нет — передавать некого
    await session.flush()

    report = await handover.hand_over(
        session,
        dialog.reply.id,
        start=partial(handoff.start, enqueue=lambda _id: None),
        skip=moves.QUESTION_SKIP,
    )

    assert report["waits"] is True
    assert str(report["reason"]).startswith(f"агент понял: {WHY} — передать лида не вышло — ")
    snap = (await reread(session, dialog.reply.id)).model_parse or {}
    assert (snap["waits"], snap[WHY_KEY]) == (True, WHY)
    assert "нет лида продаж" in snap["handoff_error"]


async def test_wants_to_talk_handover_writes_no_reason_for_the_telemarketer(
    session: AsyncSession,
) -> None:
    """У «хочет говорить» причины для телемаркетолога нет: сообщение — в прежнем формате."""
    dialog = await asked(session)

    await handover.hand_over(
        session, dialog.reply.id, start=partial(handoff.start, enqueue=lambda _id: None)
    )

    snap = (await reread(session, dialog.reply.id)).model_parse or {}
    assert WHY_KEY not in snap
    assert snap["reason"] == "агент понял: хочет говорить — передан телемаркетологу"


# --- телемаркетолог: строка «Причина: …» в Telegram и в примечании к сделке ----------------


def test_message_puts_the_reason_after_the_link_and_before_the_phone() -> None:
    lines = wording.message(DEAL, 7, HandoffKommo.DONE, phones=("+48 601 234 567",), why=WHY)

    assert lines.split("\n") == [
        "Новый лид",
        "Эмейл Рассылка",
        f"Ссылка на сделку в коммо: {DEAL}",
        f"Причина: {WHY}",
        "Телефон: +48 601 234 567",
    ]
    assert wording.message(DEAL, 7, HandoffKommo.DONE, why="  ").count("\n") == 2


def test_note_puts_the_reason_after_the_sender_and_none_without_it() -> None:
    lines = wording.note(_card(why=WHY)).split("\n")

    assert lines[1:3] == ["От: ivan@acme.example.test", f"Причина: {WHY}"]
    assert not any(line.startswith("Причина") for line in wording.note(_card()).split("\n"))


async def test_telemarketer_gets_the_reason_in_telegram_and_in_the_deal_note(
    session: AsyncSession, http: httpx.AsyncClient, api: Recorder, alerts: Alerts
) -> None:
    """Сквозной путь: задача агента передаёт лида, задача передачи пишет сделку и сообщение."""
    dialog = await asked(session, links=False)
    queued: list[int] = []
    await handover.hand_over(
        session,
        dialog.reply.id,
        start=partial(handoff.start, enqueue=queued.append, now=lambda: NOW),
        skip=moves.QUESTION_SKIP,
    )
    kommo = KommoFixture()

    [handoff_id] = queued
    await handoff.process(session, handoff_id, deps(http, alerts, kommo))

    message = f"{HEAD}Ссылка на сделку в коммо: {DEAL}\nПричина: {WHY}"
    assert sent(api) == [(PERSONAL, message), (GROUP, message)]
    [note] = kommo.leads[9301].notes.values()
    assert f"Причина: {WHY}" in note.split("\n")
