"""Адрес accept_all в гипотезе с частыми отказами доставки — первое письмо не уходит.

Счёт — правилами воронки (`funnel.journey`): путь лида заводится прямо в базу
(`tests/test_sales_funnel_rows.py`). Сборка, решение партией, автосборка, окно автоотправки и
отправка — настоящие, почта — нулевой транспорт с памятью. Адреса выдуманы (`*.example.test`).
"""

from __future__ import annotations

import re
from collections import Counter
from pathlib import Path

import pytest
from backend.config import sales_accept_all as accept_all_cfg
from backend.config._base import spared
from backend.features.core.domain import MessageStatus
from backend.features.core.models.outreach import MessageModel
from backend.features.letters import followups
from backend.features.letters.chain import FIRST_STEP
from backend.features.letters.sending import NotReadyError, Sending
from backend.features.sales import (
    accept_all,
    auto_lines,
    autobuild,
    autosend_window,
    hypotheses,
    queue,
    queue_plan,
    unconfirmed,
)
from backend.features.sales.accept_all import Closed, Tally
from backend.features.sales.models import SalesLeadModel, SalesThreadModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from tests import test_sales_send_world as w
from tests.test_sales_funnel_rows import Lead, Rows
from tests.test_sales_send import FIRST_DUE, _seen, _transports

ACCEPT_ALL = "hunter:accept_all"
JANE = "jane@acme.example.test"
OLGA = "olga@beta.example.test"
#: Слова гипотезы, где из шести писем на accept_all вернулись четыре, при пороге 5%.
FOUR_OF_SIX = Tally(6, 4).words(5.0)


@pytest.fixture
async def world(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> w.World:
    """Подключённые продажи; порог и выборка — умолчания настройки, явно."""
    found = await w.world(session, monkeypatch)
    monkeypatch.setattr(accept_all_cfg, "BOUNCE_PCT", 5.0)
    monkeypatch.setattr(accept_all_cfg, "MIN_SENT", 20)
    return found


async def _lead(rows: Rows, hypothesis_id: int, email: str, status: str = ACCEPT_ALL) -> Lead:
    """Лид пути воронки с адресом, который проверяльщик назвал `status`."""
    lead = await rows.lead(hypothesis_id, email)
    made = await rows.session.get(SalesLeadModel, lead.lead_id)
    assert made is not None
    made.verification_status = status
    await rows.session.flush()
    return lead


async def _history(
    session: AsyncSession,
    hypothesis_id: int,
    *,
    sent: int,
    bounced: int,
    tag: str = "past",
    days_ago: int = 3,
) -> None:
    """Лиды гипотезы на accept_all, которым первое письмо ушло `days_ago` дней назад (меньше нуля —
    позже `NOW`); у первых `bounced` — отказ."""
    rows = Rows(session)
    for n in range(sent):
        lead = await _lead(rows, hypothesis_id, f"{tag}{n}@{tag}{n}.example.test")
        outcome = MessageStatus.BOUNCED if n < bounced else MessageStatus.DELIVERED
        await rows.letter(lead, step=FIRST_STEP, status=outcome, days_ago=days_ago)


# --- доля, выборка и слова --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("sent", "bounced", "over"),
    [
        (6, 4, True),  # несколько отказов подряд закрывают гипотезу, не дожидаясь выборки
        (3, 2, True),
        (19, 1, False),  # один отказ на первых письмах — нет: доля считается от выборки 20
        (20, 1, False),
        (40, 2, False),  # ровно порог — не выше
        (41, 3, True),
        (0, 0, False),
    ],
)
def test_the_share_counts_from_the_sample_while_letters_are_few(
    sent: int, bounced: int, over: bool
) -> None:
    assert Tally(sent, bounced).over(5.0, 20) is over


def test_a_zero_limit_turns_the_rule_off() -> None:
    assert Tally(10, 10).over(0.0, 20) is False


def test_the_words_name_the_share_the_letters_and_the_limit() -> None:
    assert FOUR_OF_SIX == (
        "accept_all в гипотезе с отказами 66,7% (4 из 6) при пороге 5% — первое письмо не уходит"
    )
    assert Tally(87, 11).words(4.5) == (
        "accept_all в гипотезе с отказами 12,6% (11 из 87) при пороге 4,5% — первое письмо не уходит"
    )


def test_only_accept_all_leads_of_a_closed_hypothesis_are_held() -> None:
    """Любой проверяльщик, только accept_all, только своя гипотеза; проверка адреса — первой."""
    shut = Closed({7: Tally(6, 4)}, 5.0)

    def lead(hypothesis_id: int, status: str) -> SalesLeadModel:
        return SalesLeadModel(email=JANE, hypothesis_id=hypothesis_id, verification_status=status)

    assert shut.why(lead(7, ACCEPT_ALL)) == FOUR_OF_SIX
    assert shut.why(lead(7, "fixture:accept_all")) == FOUR_OF_SIX
    assert shut.why(lead(7, "hunter:valid")) is None
    assert shut.why(lead(8, ACCEPT_ALL)) is None
    assert accept_all.first_letter(lead(7, "hunter:unknown"), shut) == unconfirmed.FIRST_LETTER
    assert accept_all.first_letter(lead(7, ACCEPT_ALL), accept_all.NOTHING) is None


# --- счёт — правилами воронки -----------------------------------------------------------------


async def test_the_tally_counts_accept_all_leads_by_the_rules_of_the_funnel(
    session: AsyncSession,
) -> None:
    """«Ушло» и «отказ» — как у экрана воронки: отказ добивки после доставки — тоже отказ, письмо
    в очереди — ещё не ушло; лиды с другим адресом не в счёте — и «accept-all» тоже: `_` в шаблоне
    LIKE не должен ловить любой знак."""
    rows = Rows(session)
    first = await rows.hypothesis("Первая выдуманная гипотеза")
    second = await rows.hypothesis("Вторая выдуманная гипотеза")
    gone = await _lead(rows, first, "gone@a.example.test")
    await rows.letter(gone, step=FIRST_STEP, status=MessageStatus.BOUNCED, days_ago=3)
    late = await _lead(rows, first, "late@b.example.test")
    await rows.letter(late, step=FIRST_STEP, status=MessageStatus.DELIVERED, days_ago=8)
    await rows.letter(late, step=1, status=MessageStatus.BOUNCED, days_ago=5)
    reached = await _lead(rows, first, "ok@c.example.test")
    await rows.letter(reached, step=FIRST_STEP, status=MessageStatus.DELIVERED, days_ago=3)
    waiting = await _lead(rows, first, "queued@d.example.test")
    await rows.letter(waiting, step=FIRST_STEP, status=MessageStatus.QUEUED, days_ago=1)
    for status, email in (
        ("hunter:valid", "valid@e.example.test"),
        ("hunter:accept-all", "x@f.example.test"),
    ):
        other = await _lead(rows, first, email, status)
        await rows.letter(other, step=FIRST_STEP, status=MessageStatus.BOUNCED, days_ago=3)
    elsewhere = await _lead(rows, second, "other@g.example.test")
    await rows.letter(elsewhere, step=FIRST_STEP, status=MessageStatus.SENT, days_ago=2)

    assert await accept_all.tallies(session) == {first: Tally(3, 2), second: Tally(1, 0)}
    assert await accept_all.tallies(session, (second,)) == {second: Tally(1, 0)}


# --- сборка и решение партией ------------------------------------------------------------------


async def test_the_build_holds_accept_all_of_a_closed_hypothesis_and_writes_the_rest(
    session: AsyncSession, world: w.World
) -> None:
    """Лид на accept_all ждёт со словами — в решении партией (вкладка «Рассылка») и в отчёте
    сборки; лиду с `valid` той же гипотезы письмо собирается."""
    await _history(session, world.hypothesis_id, sent=6, bounced=4)
    await w.lead(session, world.hypothesis_id, JANE, verification_status=ACCEPT_ALL)
    olga = await w.lead(session, world.hypothesis_id, OLGA, verification_status="hunter:valid")

    decided = await queue_plan.decisions(session, hypothesis_id=world.hypothesis_id)
    report = await queue.build(
        session, w.CorridorRewriter(), hypothesis_id=world.hypothesis_id, limit=5
    )

    assert (decided.writes, decided.waits) == (
        {world.hypothesis_id: 1},
        {world.hypothesis_id: Counter({FOUR_OF_SIX: 1})},
    )
    assert (report.prepared, dict(report.waiting)) == (1, {FOUR_OF_SIX: 1})
    assert await accept_all.closed_for(session, [olga]) is accept_all.NOTHING


async def test_another_hypothesis_keeps_writing_to_accept_all(
    session: AsyncSession, world: w.World
) -> None:
    """Правило — по гипотезе: где accept_all возвращаются редко (один отказ из шести — от выборки
    20 это 5%, не выше), им пишут; закрытая гипотеза — не кандидат автосборки."""
    other = (await hypotheses.add(session, "Другая выдуманная гипотеза", None)).id
    await _history(session, world.hypothesis_id, sent=6, bounced=4, tag="closed")
    await _history(session, other, sent=6, bounced=1, tag="open")
    await w.lead(session, world.hypothesis_id, JANE, verification_status=ACCEPT_ALL)
    await w.lead(session, other, OLGA, verification_status=ACCEPT_ALL)

    decided = await queue_plan.decisions(session)
    found = {hypothesis_id for hypothesis_id, _ in await autobuild.candidates(session, now=w.NOW)}

    assert decided.writes == {other: 1}
    assert decided.waits == {world.hypothesis_id: Counter({FOUR_OF_SIX: 1})}
    assert found == {other}


async def test_a_zero_limit_lets_every_accept_all_letter_be_written(
    session: AsyncSession, world: w.World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(accept_all_cfg, "BOUNCE_PCT", 0.0)
    await _history(session, world.hypothesis_id, sent=6, bounced=6)
    await w.lead(session, world.hypothesis_id, JANE, verification_status=ACCEPT_ALL)

    report = await queue.build(
        session, w.CorridorRewriter(), hypothesis_id=world.hypothesis_id, limit=5
    )

    assert await accept_all.closed(session) is accept_all.NOTHING
    assert (report.prepared, dict(report.waiting)) == (1, {})


# --- письмо, собранное до того, как гипотеза закрылась; цепочка с ушедшим письмом --------------


async def _built(session: AsyncSession, world: w.World) -> dict[str, MessageModel]:
    """Первые письма Jane (accept_all) и Olga (`valid`) — сборкой, пока гипотеза открыта."""
    await w.lead(session, world.hypothesis_id, JANE, verification_status=ACCEPT_ALL)
    await w.lead(session, world.hypothesis_id, OLGA, verification_status="hunter:valid")
    await queue.build(session, w.CorridorRewriter(), hypothesis_id=world.hypothesis_id, limit=5)
    rows = await session.execute(
        select(SalesLeadModel.email, MessageModel)
        .join(SalesThreadModel, SalesThreadModel.thread_id == MessageModel.thread_id)
        .join(SalesLeadModel, SalesLeadModel.id == SalesThreadModel.lead_id)
    )
    return dict(rows.tuples().all())


async def test_a_letter_built_before_the_hypothesis_closed_waits_with_its_own_words(
    session: AsyncSession, world: w.World
) -> None:
    """Отказы пришли после сборки: письмо на accept_all автосборка не пересобирает, проход не берёт
    в окно, прогноз называет своими словами, а отправка не пускает. Письмо лида, чей адрес
    перепроверка назвала `unknown`, — прежними словами рядом."""
    letters = await _built(session, world)
    olga = await session.scalar(select(SalesLeadModel).where(SalesLeadModel.email == OLGA))
    assert olga is not None
    assert set(letters) == {JANE, OLGA}
    olga.verification_status = "hunter:unknown"
    await _history(session, world.hypothesis_id, sent=6, bounced=4)

    waiting = await autosend_window.in_window(session, w.NOW)

    assert (await autobuild.queued(session)).held == {letters[JANE].id, letters[OLGA].id}
    assert (waiting.queued, waiting.held, waiting.closed) == (0, 2, 1)
    assert autosend_window.held(waiting) == autosend_window.BOTH.format(
        2, autosend_window.HELD.format(1), autosend_window.CLOSED.format(1)
    )
    assert await autosend_window.queue_stuck(session) == {
        autosend_window.HELD.format(1): 1,
        autosend_window.CLOSED.format(1): 1,
    }
    with pytest.raises(NotReadyError, match=re.escape(FOUR_OF_SIX)):
        await Sending(session, _transports(), now=w.NOW).send(letters[JANE].id)


@pytest.mark.parametrize(
    ("held", "closed", "head"),
    [
        (1, 1, "письма очереди на адреса accept_all ждут (1)"),
        (2, 1, "письма очереди ждут (2)"),
        (1, 0, "письма очереди ждут проверки адреса (1)"),
    ],
)
def test_the_short_autosend_line_names_accept_all_and_counts_every_held_letter(
    held: int, closed: int, head: str
) -> None:
    """Строка у значка — голова причины (`auto_lines.reason_head`, до первого «: », « — », «; »).
    У писем на accept_all закрытых гипотез голова своя, при обеих причинах в голове общий счёт.
    Находка стенда 08.12: голова теряла accept_all, а при обеих причинах называла одно письмо из двух."""
    waiting = autosend_window.Waiting(queued=0, ids=(), held=held, closed=closed)

    assert auto_lines.reason_head(autosend_window.held(waiting)) == head


async def test_a_written_accept_all_lead_keeps_its_chain_when_the_hypothesis_closes(
    session: AsyncSession, world: w.World
) -> None:
    """Первое письмо Jane ушло, днём позже у гипотезы пошли отказы — она закрыта для первых писем
    accept_all, а добивка Jane уходит в срок: правило держит только первое письмо (решение
    владельца 04.12). Письмо Jane тоже в счёте — ушло и не вернулось."""
    letters = await _built(session, world)
    source = _transports()
    await Sending(session, source, now=w.NOW).send(letters[JANE].id)
    await _history(session, world.hypothesis_id, sent=6, bounced=4, days_ago=-1)
    jane = await session.scalar(select(SalesLeadModel).where(SalesLeadModel.email == JANE))
    assert jane is not None

    report = await followups.send_due(session, transport=source, limit=5, now=FIRST_DUE)

    assert await accept_all.closed_for(session, [jane]) == Closed(
        {world.hypothesis_id: Tally(7, 4)}, 5.0
    )
    assert (report.sent, report.waiting, report.postponed) == (1, 0, 0)
    assert [outgoing.to for outgoing in _seen(source)] == [JANE, JANE]


# --- настройка порога ---------------------------------------------------------------------------

ROOT = Path(__file__).resolve().parents[1]
BOUNCE, LEAST = "SALES_ACCEPT_ALL_BOUNCE_PCT", "SALES_ACCEPT_ALL_MIN_SENT"


def _read(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> tuple[float, int, list[str]]:
    """Настройка порога, прочитанная при окружении `env` (обе переменные заданы — `.env` рядом не
    перекрывает), и непрочитанные переменные."""
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    found, unread = spared(accept_all_cfg._AcceptAll, accept_all_cfg._FALLBACKS)
    return found.bounce_pct, found.min_sent, sorted(unread)


def test_the_sample_sets_the_owner_threshold(monkeypatch: pytest.MonkeyPatch) -> None:
    """Образец `.env.example` — порог 6% и выборка 20: из него собирают `.env` развёртывания."""
    sample = {}
    for line in (ROOT / ".env.example").read_text(encoding="utf-8").splitlines():
        name, sep, value = line.partition("=")
        if sep and name in (BOUNCE, LEAST):
            sample[name] = value

    assert _read(monkeypatch, sample) == (6.0, 20, [])
    assert _read(monkeypatch, {BOUNCE: "2.5", LEAST: "50"}) == (2.5, 50, [])


@pytest.mark.parametrize(
    ("env", "taken"),
    [
        ({BOUNCE: "6%", LEAST: "50"}, (6.0, 50, [BOUNCE])),
        ({BOUNCE: "2.5", LEAST: "0"}, (2.5, 20, [LEAST])),
        ({BOUNCE: "101", LEAST: "полсотни"}, (6.0, 20, [BOUNCE, LEAST])),
    ],
)
def test_a_typo_takes_the_default_so_the_rule_stays_on(
    monkeypatch: pytest.MonkeyPatch, env: dict[str, str], taken: tuple[float, int, list[str]]
) -> None:
    """Опечатка процессы не роняет и правило не выключает: умолчание поля, остальное — как задано."""
    assert _read(monkeypatch, env) == taken


@pytest.mark.parametrize(
    ("sent", "bounced", "over"),
    [
        (100, 6, False),  # ровно 6,0% — гипотеза открыта
        (1000, 61, True),  # 6,1% — закрыта
        (19, 1, False),  # писем меньше выборки: доля от 20 — 5%
        (10, 2, True),  # от выборки 20 — 10%
    ],
)
def test_the_default_is_six_percent_and_only_a_share_above_it_closes(
    sent: int, bounced: int, over: bool
) -> None:
    """Порог по умолчанию — 6% и у поля, и у запасного значения на опечатку; закрывает только доля
    строго выше порога."""
    assert accept_all_cfg._AcceptAll.model_fields["bounce_pct"].default == 6.0
    assert accept_all_cfg._FALLBACKS[BOUNCE].value == 6.0
    assert Tally(sent, bounced).over(6.0, 20) is over
