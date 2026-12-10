"""Окно судьи сегмента: сайты судятся скользящим окном, полосы ложатся чекпоинтами под условием.

Механика одна у прохода прогона (`segment_judging.judge_run`) и у пересуда после правки описания
(`segment_rejudge.py`); чем они различаются — кого судят, мимо ли кэша, по какому тексту и куда
ложится полоса (`Sink`).

- **Окно, а не партии** (`SALES_SEGMENT_JUDGE_CONCURRENCY`, своя настройка продаж — общий
  `JUDGE_CONCURRENCY` у судьи доноров): до N сайтов разом, освободилось место — берётся
  следующий. Партия ждала самый медленный сайт (главная — до 12 с на попытку), и окно стояло.
- **Чекпоинт** — каждые `BATCH` вердиктов одной транзакцией: полосы и вердикты; строку расхода
  пишет сам вызов модели (`post_chat`). Сессию трогает только сам проход, задачи окна — сеть.
- **Потолок модели продаж** — проверка до первого сайта и после каждого чекпоинта
  (`usage.ensure_llm_within_cap`) и отказ самого вызова (строгий потолок ядра, `_land`): новые
  сайты не берутся, начатые доходят, проход встаёт словами (`JudgeTally.stopped`). Так же — нет
  кредитов у ключа (`NO_CREDITS`): сайт без ответа не ложится «на проверку», а ждёт «Продолжить».
- **Полоса ложится одной строкой UPDATE под условием** (`land`): решение человека, пришедшее
  посреди прохода, судья не переписывает. С полосой — слова, время и решавший судьи в своих
  колонках (`judge_reason`, `judged_at`, `judged_by`): решение человека затирает причину, время и
  «кто решил», а их — нет.
- **Кэш** (`segment_cache`): факты того же домена, гипотезы, версии промпта и описания модель
  второй раз не спрашивает и токенов за них не платит — полосу по ним ставит таблица правил заново
  (`segment_judge.settle`) по нынешнему полю гипотезы и разбору описания: правка поля — пересуд без
  модели. Без фактов и не правило — не вердикт: не отдаётся.
- **Язык писем прогона** (`Ask.letters`): сайт уверенно на другом языке — вердикт «отказал бы»
  словами до модели (`segment_judge.by_language`), и факты из кэша он тоже перекрывает: кэш — знание
  гипотезы, а язык писем — у каждого прогона свой.
- **Разбор описания и поле гипотезы** (`Ask.scope`, `Ask.policy`) — одни на проход: разбор делается
  до окна (`segment_scope`), его сбой — «на проверку» словами у каждого сайта, а не «мест нет».
"""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol

import httpx
from sqlalchemy import ColumnElement, update
from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import sales as sales_cfg
from backend.config.judge import JudgeMode
from backend.features.core import usage
from backend.features.sales import usage_cap
from backend.features.sales.hypothesis_countries import CountryPolicy
from backend.features.sales.segment_cache import Known, cached, relabel, remember, verdict_row
from backend.features.sales.segment_judge import (
    JUDGE_OFF,
    PROMPT_VERSION,
    Said,
    SegmentClient,
    SegmentVerdict,
    SiteText,
    Spent,
    by_host,
    by_language,
    decide,
    effective,
    segment_digest,
    settle,
    site_text,
)
from backend.features.sales.segment_models import Decider, Lane, SalesSegmentCandidateModel
from backend.features.sales.segment_scope import Scope
from backend.features.sales.segment_text import page_home, serp_page

logger = logging.getLogger(__name__)

#: Вердиктов на чекпоинт: полосы, вердикты и строка расхода — одной транзакцией.
BATCH = 20
#: У ключа модели нет кредитов посреди прохода (слово владельца 20.10.2026).
NO_CREDITS = "модель без кредитов — пополните счёт и нажмите «Продолжить»"
#: Токены раздельно в итоге прохода (`JudgeTally`): копятся от прохода к проходу, как `tokens`.
#: У прогона, судившегося до разбивки, ранние токены есть только в `tokens`: раздельно
#: неизвестное у такого отчёта — `tokens` без ввода и вывода, а не `unsplit_tokens`.
SPLIT_TOKENS = ("prompt_tokens", "completion_tokens", "unsplit_tokens", "reasoning_tokens")

Candidate = SalesSegmentCandidateModel


@dataclass(slots=True)
class JudgeTally:
    """Что судья сделал за проход. Числа — в отчёт прогона."""

    judged: int = 0
    from_cache: int = 0
    by_rule: int = 0
    #: Модель не ответила: вердикта нет, домен — человеку и следующему проходу.
    unanswered: int = 0
    #: Ответ обрезан потолком вывода (`segment_judge.CUT_OFF`) — у не ответившей или у второго
    #: вопроса цитате (сайт тогда «на проверку» и не в `unanswered`): доля за прогон — по ним.
    cut_off: int = 0
    unanswered_reason: str | None = None
    #: «Нет» судьи (модель или язык сайта): в `enforce` отсечены, в наблюдении — «судья отказал бы».
    would_cut: int = 0
    #: Упали мимо судьи (ошибка кода): остались неосуждёнными, следующий проход повторит.
    failed: int = 0
    tokens: int = 0
    #: Те же токены раздельно (`segment_judge.Spent`): ввод, вывод (с рассуждением) — у вывода
    #: своя цена; провайдер не назвал раздельно — в `unsplit_tokens`. Сумма трёх — `tokens`.
    #: `reasoning_tokens` — сколько из вывода ушло на рассуждение (часть вывода, не слагаемое).
    prompt_tokens: int = 0
    completion_tokens: int = 0
    unsplit_tokens: int = 0
    reasoning_tokens: int = 0
    #: Потолок модели выбран: почему проход остановлен.
    stopped: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            # Версия промпта: токены на сайт в смете — из прогонов той же (`segment_history`).
            "prompt_version": PROMPT_VERSION,
            "judged": self.judged,
            "from_cache": self.from_cache,
            "by_rule": self.by_rule,
            "unanswered": self.unanswered,
            "cut_off": self.cut_off,
            "unanswered_reason": self.unanswered_reason,
            "would_cut": self.would_cut,
            "failed": self.failed,
            "tokens": self.tokens,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "unsplit_tokens": self.unsplit_tokens,
            "reasoning_tokens": self.reasoning_tokens,
            "stopped": self.stopped,
        }

    def spend(self, verdict: SegmentVerdict) -> None:
        """Токены вызова — в счёт прохода: всего и раздельно."""
        self.paid(verdict.tokens, verdict.spent)

    def paid(self, tokens: int, spent: Spent | None) -> None:
        """Токены вызова модели (у второго шанса цитате — двух) — всего и раздельно
        (`segment_judge.Spent`); не названные раздельно — «раздельно неизвестно»."""
        split = spent if spent is not None else Spent(0, 0, unsplit=tokens)
        self.tokens += tokens
        self.prompt_tokens += split.prompt
        self.completion_tokens += split.completion
        self.unsplit_tokens += split.unsplit
        self.reasoning_tokens += split.reasoning


@dataclass(frozen=True, slots=True)
class Site:
    """Кандидат глазами судьи — снимок без строки базы: задачи окна сессию не трогают."""

    candidate_id: int
    domain_id: int
    hypothesis_id: int
    host: str
    title: str | None
    description: str | None
    #: Текст, который видел прошлый суд (`site_text`): по нему судит пересуд.
    stored: str | None = None
    #: Страница выдачи: главная судье — её хоста, при сбое — корня (`segment_text.page_home`); не
    #: открылась и та — текст самой страницы (`segment_text.serp_page`).
    page_url: str | None = None

    @classmethod
    def of(cls, candidate: Candidate, host: str) -> Site:
        return cls(
            candidate.id,
            candidate.domain_id,
            candidate.hypothesis_id,
            host,
            candidate.page_title,
            candidate.page_description,
            candidate.site_text,
            candidate.page_url,
        )


@dataclass(frozen=True, slots=True)
class Ask:
    """Как судить: описание сегмента, режим, модель (пусто — судья выключен), главные сайтов."""

    segment: str
    mode: JudgeMode
    client: SegmentClient | None
    home: httpx.AsyncClient | None
    moment: datetime
    #: Кэш вердиктов: пересуд идёт мимо него — правка описания и есть вопрос заново.
    cached: bool = True
    #: Судить по тексту прошлого суда, не открывая главную: пересуд.
    stored_text: bool = False
    #: Язык писем прогона (`SalesSegmentRunModel.language`): сайт уверенно на другом — «отказал бы»
    #: словами (`segment_judge.by_language`); главная просится на нём (`segment_text.page_home`).
    #: Пусто — язык не сверяется, главная — как раньше.
    letters: str | None = None
    #: Разбор описания (`segment_scope`); пусто — разбор не удался: сайты — «на проверку» словами.
    scope: Scope | None = None
    #: Поле гипотезы «страны компаний» (`hypothesis_countries`).
    policy: CountryPolicy = field(default_factory=CountryPolicy)


@dataclass(frozen=True, slots=True)
class Judged:
    """Вердикт по кандидату и текст, по которому он вынесен."""

    verdict: SegmentVerdict | None
    text: SiteText
    cached: bool = False


@dataclass(frozen=True, slots=True)
class Landing:
    """Что ложится на кандидата: полоса и всё, чем она подтверждена."""

    lane: Lane
    reason: str | None
    verdict: Lane | None = None
    quote: str | None = None
    decided_by: Decider | None = None
    model: str | None = None
    unanswered: bool = False
    #: Текст, по которому судили; пусто — прежний остаётся (стоп-лист текста не читает).
    site_text: str | None = None

    def values(self, moment: datetime | None) -> dict[str, Any]:
        """Колонки кандидата. «Когда решено» — у решённого правилом или моделью."""
        found: dict[str, Any] = {
            "lane": self.lane,
            "reason": self.reason,
            "verdict": self.verdict,
            "quote": self.quote,
            "decided_by": self.decided_by,
            "model": self.model,
            "unanswered": self.unanswered,
            "decided_at": None if self.decided_by is None else moment,
        }
        if self.site_text is not None:
            found["site_text"] = self.site_text
        return found

    def by_judge(self, moment: datetime) -> dict[str, Any]:
        """Колонки кандидата от судьи: те же и его слова, время и решавший (правило, модель, язык) в
        своих колонках (`judge_reason`, `judged_at`, `judged_by`) — решение человека их не трогает,
        по ним «Судья: …» и отмена (`segment_undo`)."""
        found = self.values(moment)
        return found | {
            "judge_reason": self.reason,
            "judged_at": found["decided_at"],
            "judged_by": found["decided_by"],
        }


def landing(judged: Judged, mode: JudgeMode) -> Landing:
    """Вердикт и режим → что ложится на кандидата."""
    text = judged.text.for_model() or None
    verdict = judged.verdict
    if verdict is None:  # судья выключен
        return Landing(Lane.REVIEW, JUDGE_OFF, site_text=text)
    if verdict.unanswered:
        return Landing(
            Lane.REVIEW, verdict.reason, model=verdict.model, unanswered=True, site_text=text
        )
    lane, reason = effective(verdict, mode)
    return Landing(
        lane, reason, verdict.lane, verdict.quote, verdict.decided_by, verdict.model, False, text
    )


def count(judged: Judged, tally: JudgeTally) -> None:
    """Счёт прохода по одному вердикту."""
    verdict = judged.verdict
    if verdict is None:
        return
    tally.spend(verdict)
    tally.cut_off += int(verdict.cut_off)
    if verdict.unanswered:
        tally.unanswered += 1
        tally.unanswered_reason = tally.unanswered_reason or verdict.reason[:300]
        return
    tally.from_cache += int(judged.cached)
    tally.judged += int(not judged.cached)
    tally.by_rule += int(verdict.decided_by is Decider.RULE)
    tally.would_cut += int(verdict.decided_by is not Decider.RULE and verdict.would_cut)


async def land(
    session: AsyncSession,
    candidate_id: int,
    found: Landing,
    moment: datetime,
    *,
    guard: ColumnElement[bool],
) -> bool:
    """Полоса — на кандидата одной строкой UPDATE, пока строка под условием `guard`; иначе —
    ничего (решил человек, завёлся лид). Объект кандидата в сессии получает те же значения. Одно
    место записи судьи — у прохода, стоп-листа и пересуда: с полосой ложатся и слова, время и
    решавший самого судьи (`Landing.by_judge`)."""
    applied = await session.scalar(
        update(Candidate)
        .where(Candidate.id == candidate_id, guard)
        .values(**found.by_judge(moment))
        .returning(Candidate.id)
        .execution_options(synchronize_session="fetch")
    )
    return applied is not None


class Sink(Protocol):
    """Куда окно отдаёт вердикты: полосы кандидатов — на чекпоинте, своим условием."""

    def take(self, site: Site, found: Landing) -> None: ...

    async def flush(self, session: AsyncSession, moment: datetime) -> None: ...


async def _text(site: Site, ask: Ask) -> SiteText:
    """Текст сайта судье: у пересуда — тот, что видел прошлый суд; иначе выдача и главная хоста
    страницы выдачи, при сбое — корня (`segment_text.page_home`, разбор — общий `check_home`): шапка
    и отрывок видимого текста (`segment_text.site_text`); не открылась и главная корня — отрывок
    текста самой страницы из выдачи (`segment_text.serp_page`). Главная и страница — на языке писем
    прогона (`Ask.letters`): у сайта с версиями по языку браузера модель видит ту же, что человек."""
    if ask.stored_text and site.stored:
        return SiteText.parse(site.stored)
    if ask.home is None:
        return site_text(title=site.title, description=site.description)
    home = await page_home(ask.home, site.host, site.page_url, language=ask.letters)
    page = (
        None
        if home.reached
        else await serp_page(ask.home, site.host, site.page_url, language=ask.letters)
    )
    return site_text(title=site.title, description=site.description, home=home, page=page)


def _recalled(site: Site, ask: Ask, known: Known) -> Judged:
    """Вердикт по знанию кэша, без модели: правило — как есть; факты — таблицей правил по нынешнему
    полю гипотезы, разбору описания и языку писем прогона. Язык сверяется по тексту, который видел
    прошлый суд, а нет его — по выдаче; не названный буквами — фактом модели из кэша (v6)."""
    stored = SiteText.parse(site.stored) if site.stored else None
    text = stored or site_text(title=site.title, description=site.description)
    language = by_language(text.without_stub(), ask.letters, known.facts)
    if known.ruled is not None:
        return Judged(language or known.ruled, text, cached=True)
    verdict = settle(
        host=site.host,
        policy=ask.policy,
        scope=ask.scope,
        said=Said(known.facts, model=known.model),
        language=language,
    )
    return Judged(verdict, text, cached=True)


async def _one(site: Site, ask: Ask, known: Known | None) -> Judged:
    """Вердикт одному сайту: правило по домену, кэш, главная, правила текста, модель. Модели
    нет — судья выключен: правило по домену режет, остальное решает человек, и прежнее знание
    из кэша не решает за него."""
    page = site_text(title=site.title, description=site.description)
    if (ruled := by_host(site.host)) is not None:
        return Judged(ruled, page)
    if ask.client is None:
        return Judged(None, page)
    if known is not None:
        return _recalled(site, ask, known)
    text = await _text(site, ask)
    verdict = await decide(
        ask.client,
        host=site.host,
        segment=ask.segment,
        text=text,
        scope=ask.scope,
        policy=ask.policy,
        letters=ask.letters,
    )
    return Judged(verdict, text)


class _Window:
    """Скользящее окно судьи: до `SALES_SEGMENT_JUDGE_CONCURRENCY` сайтов разом; чекпоинт —
    каждые `BATCH` вердиктов. Сессию трогает только сам проход, задачи окна — сеть."""

    def __init__(self, session: AsyncSession, ask: Ask, sink: Sink, tally: JudgeTally) -> None:
        self.session, self.ask, self.sink, self.tally = session, ask, sink, tally
        self.limit = max(1, sales_cfg.SEGMENT_JUDGE_CONCURRENCY)
        self.digest = segment_digest(ask.segment)
        self.known: dict[int, Known] = {}
        self.running: dict[asyncio.Task[Judged], Site] = {}
        self.rows: list[dict[str, Any]] = []
        #: Полосы по фактам из кэша: переписывают полосу и слова строки кэша, но не её цену.
        self.relabeled: list[dict[str, Any]] = []
        self.landed = 0
        self.spent = tally.tokens
        self.cap_checked = False

    async def run(self, sites: Sequence[Site]) -> None:
        await self._recall(sites)
        queue = deque(sites)
        try:
            while await self._fill(queue):
                await self._settle()
        finally:
            for task in self.running:
                task.cancel()
        await self._checkpoint()

    async def _recall(self, sites: Sequence[Site]) -> None:
        """Кэш — только когда судья зовётся и проход не мимо кэша (пересуд)."""
        if not sites or self.ask.client is None or not self.ask.cached:
            return
        self.known = await cached(
            self.session,
            hypothesis_id=sites[0].hypothesis_id,
            digest=self.digest,
            domain_ids=[site.domain_id for site in sites],
            now=self.ask.moment,
        )

    async def _fill(self, queue: deque[Site]) -> bool:
        """Добрать окно; `False` — ждать нечего: сайтов нет или потолок выбран, а окно пусто."""
        while queue and len(self.running) < self.limit and await self._within_cap():
            site = queue.popleft()
            known = self.known.get(site.domain_id)
            self.running[asyncio.create_task(_one(site, self.ask, known))] = site
        return bool(self.running)

    async def _within_cap(self) -> bool:
        """Потолок модели — до первого сайта и после каждого чекпоинта: расход пишется на нём."""
        if self.tally.stopped is not None:
            return False
        if self.ask.client is None or self.cap_checked:
            return True
        self.cap_checked = True
        own = usage_cap.sales_cap()
        try:
            await usage.ensure_llm_within_cap(self.session, now=self.ask.moment, own=own)
        except usage.LlmCapExceededError as exc:
            logger.warning("судья сегмента остановлен потолком модели", extra={"error": str(exc)})
            self.tally.stopped = str(exc)
            return False
        return True

    async def _settle(self) -> None:
        """Кончившиеся сайты — по одному; набралось `BATCH` вердиктов — чекпоинт."""
        done, _ = await asyncio.wait(self.running, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            self._land(self.running.pop(task), task)
            if self.landed >= BATCH:
                await self._checkpoint()

    def _land(self, site: Site, task: asyncio.Task[Judged]) -> None:
        if isinstance(error := task.exception(), usage.LlmCapExceededError):
            logger.warning("судья сегмента остановлен потолком модели", extra={"error": str(error)})
            self.tally.stopped = str(error)  # сайт не судили: ждёт, новых окно не берёт
            return
        if error is not None:
            # Судья не та ступень, ради которой стоит терять оплаченную выдачу: кандидат
            # остаётся как был, следующий проход повторит его.
            logger.warning(
                "судья сегмента упал на сайте", extra={"host": site.host, "error": repr(error)}
            )
            self.tally.failed += 1
            return
        judged = task.result()
        if judged.verdict is not None and judged.verdict.no_credits:
            self.tally.stopped = NO_CREDITS  # сайт не судили: ждёт, новых окно не берёт
            return
        count(judged, self.tally)
        self.sink.take(site, landing(judged, self.ask.mode))
        verdict = judged.verdict
        if verdict is not None and verdict.proven:
            row = verdict_row(
                domain_id=site.domain_id,
                hypothesis_id=site.hypothesis_id,
                verdict=verdict,
                digest=self.digest,
                moment=self.ask.moment,
            )
            (self.relabeled if judged.cached else self.rows).append(row)
        self.landed += 1

    async def _checkpoint(self) -> None:
        """Полосы и вердикты с прошлого чекпоинта — одной транзакцией; строку расхода за токены пишет
        сам вызов модели (`post_chat`)."""
        if not self.landed and self.tally.tokens == self.spent:
            return
        await self.sink.flush(self.session, self.ask.moment)
        await remember(self.session, self.rows)
        await relabel(self.session, self.relabeled)
        await self.session.commit()
        self.rows, self.relabeled = [], []
        self.landed, self.spent, self.cap_checked = 0, self.tally.tokens, False


async def judge_sites(
    session: AsyncSession, sites: Sequence[Site], ask: Ask, sink: Sink, tally: JudgeTally
) -> None:
    """Судить сайты окном; полосы кладёт `sink` на каждом чекпоинте. Коммит — здесь."""
    await _Window(session, ask, sink, tally).run(sites)
