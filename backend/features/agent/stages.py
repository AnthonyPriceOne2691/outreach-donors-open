"""Этап агента переписки: что у этапа своё, а что — общий механизм.

Механизм один на все этапы: кому черновик положен, запись, петля правки,
решения человека, автопилот. Этап даёт свои части — с чего начать настройки,
на чьей он стороне цены, промпт, модель и операцию расхода, свой потолок
расхода, бриф до письма, судью, крючок уведомления, предел правок и причины
отклонения черновика.
Новый этап — строка реестра `AGENT_STAGES`, а не ветка `if stage is …`
в механизме.

**Бриф — до письма** (`brief`): этап смотрит на переписку и говорит, что агенту
знать (факты строками), не писать ли вовсе (skip двух видов), что запомнить
для калибровки (`meta`, ложится в черновик) и чьим именем подписать черновик
(`sign_as`; не назвал — общим именем отправителя). `no_reply` — ответ не нужен,
черновик `skipped`; `human` — агент не берётся, черновик `escalated` без
текста: модель в обоих случаях не зовётся.

**Судья — после письма** (`guard`): получает черновик, письмо собеседника и
факты брифа и выносит `Verdict` — пропустить, вернуть на правку с причинами
словами или отдать человеку. Судьи нет — черновик не проверяется сверх того,
что проверяет писатель (`writer.checked`). Вердикт `block` уходит писателю
ключом `rewrite` запроса (прежний черновик и что исправить): промпт этапа с
судьёй обязан о нём знать, как и о ключе `facts`, если бриф даёт факты.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import llm as llm_cfg
from backend.config import sales as sales_cfg
from backend.features.agent.settings import AgentSettings, UnknownAgentStageError, defaults
from backend.features.agent.writer import PROMPT_PATH, PROMPT_VERSION, Turn
from backend.features.core.domain import DraftStatus, Stage
from backend.features.core.models.outreach import ReplyModel
from backend.features.core.usage import OwnCap
from backend.features.replies import empty_reply
from backend.features.sales.agent import parts as sales


class PriceSide(StrEnum):
    """На чьей стороне цены этап: предел цены — потолок или пол."""

    #: Мы покупаем: дороже предела не соглашаемся (доноры).
    BUY = "buy"
    #: Мы продаём: дешевле предела не отдаём (рекламодатели).
    SELL = "sell"


class SkipKind(StrEnum):
    #: Ответ не нужен («спасибо, получил») — черновик `skipped`.
    NO_REPLY = "no_reply"
    #: Агент не берётся — черновик `escalated` без текста, решает человек.
    HUMAN = "human"


@dataclass(frozen=True, slots=True)
class Skip:
    kind: SkipKind
    #: Почему — словами: её видит человек.
    reason: str


@dataclass(frozen=True, slots=True)
class Conversation:
    """Что этап видит до письма: переписка после очистки и настройки."""

    stage: Stage
    thread_id: int
    reply_id: int
    turns: tuple[Turn, ...]
    settings: AgentSettings
    #: Что общая очистка убрала из писем собеседника (`agent/cleaning.py`):
    #: бриф может отдать такой ответ человеку.
    cleaned: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Brief:
    """Ответ этапа до письма: факты, пропуск с причиной, мета для калибровки."""

    facts: tuple[str, ...] = ()
    skip: Skip | None = None
    meta: Mapping[str, Any] = field(default_factory=dict)
    #: Чьим именем подписать черновик. `None` — общим именем отправителя
    #: `OUTREACH_SENDER_NAME`, как до шва; пустое имя — отказ, а не письмо без подписи.
    sign_as: str | None = None

    def __post_init__(self) -> None:
        if self.sign_as is not None and not self.sign_as.strip():
            raise ValueError("пустое имя подписи — задай имя или None")


class VerdictKind(StrEnum):
    ALLOW = "allow"
    BLOCK = "block"
    ESCALATE = "escalate"


@dataclass(frozen=True, slots=True)
class Verdict:
    """Решение судьи. `reasons` — словами: при `block` они уходят писателю."""

    kind: VerdictKind
    reasons: tuple[str, ...] = ()
    #: Сколько судья потратил токенов — пишется в расход этапа.
    tokens: int = 0


@dataclass(frozen=True, slots=True)
class GuardInput:
    """Что судья видит: черновик, письмо собеседника, факты брифа."""

    stage: Stage
    draft: str
    incoming: str
    facts: tuple[str, ...]
    settings: AgentSettings
    #: 0 — первый черновик, дальше — номер правки.
    attempt: int


@dataclass(frozen=True, slots=True)
class DraftNotice:
    """Черновик записан — что о нём знает крючок уведомления этапа."""

    draft_id: int
    reply_id: int
    thread_id: int
    stage: Stage
    status: DraftStatus
    reason: str | None


#: Причина «другое»: экран шлёт её со словами человека — «другое: …». Без слов
#: она ничего не объясняет, и у этапа со строгим списком её не примут.
OTHER_REASON = "другое"

BriefHook = Callable[[AsyncSession, Conversation], Awaitable[Brief]]
Guard = Callable[[GuardInput], Awaitable[Verdict]]
OnDraft = Callable[[DraftNotice], Awaitable[None]]


async def no_brief(_session: AsyncSession, _conversation: Conversation) -> Brief:
    """Бриф этапа, которому до письма нечего добавить: пишем по настройкам."""
    return Brief()


async def advertiser_brief(session: AsyncSession, conversation: Conversation) -> Brief:
    """Бриф рекламодателя: ответ пришёл без текста и вложений (`replies/empty_reply.py`,
    10.12.2026) — отвечать не на что, черновика нет: переспрашивает система или человек. Иначе
    пишем по настройкам, как прежде."""
    reply = await session.get(ReplyModel, conversation.reply_id)
    if reply is not None and await empty_reply.found(session, reply):
        return Brief(skip=Skip(SkipKind.NO_REPLY, empty_reply.LINE))
    return Brief()


#: Причины отклонить черновик — общий короткий список. Этап со своим разговором
#: даёт свой (`AgentStage.reject_reasons`); «другое» с текстом экран добавляет
#: всегда. Причина — датасет докрутки агента, поэтому выбор, а не поле.
REJECT_REASONS: tuple[str, ...] = (
    "не о том",
    "неверный факт или цена",
    "не тот тон",
    "длинно",
    "надо было промолчать",
)


@dataclass(frozen=True, slots=True)
class AgentStage:
    """Части агента, свои у этапа. Всё, кроме умолчаний и стороны цены, —
    с умолчанием «как у первых двух этапов»."""

    defaults: AgentSettings
    price: PriceSide
    prompt: Path = PROMPT_PATH
    prompt_version: str = PROMPT_VERSION
    model: str = llm_cfg.AGENT_MODEL
    usage_operation: str = "agent_draft"
    #: Может ли этап отвечать без человека. Флаг кода, а не настройка экрана:
    #: включить автопилот этапу — решение, которое подписывает владелец.
    autopilot: bool = False
    brief: BriefHook = no_brief
    guard: Guard | None = None
    #: Операция расхода судьи; `None` — расход судьи идёт операцией черновика.
    guard_operation: str | None = None
    #: Операция расхода брифа, если бриф сам зовёт модель (ситуация письма у
    #: продаж): её, как черновик и судью, считает свой потолок черновиков.
    #: Бриф проверяет потолок до вызова сам — шов проверяет его перед писателем.
    brief_operation: str | None = None
    #: Свой дневной потолок этапа поверх общего и потолка черновиков (`guarding.drafts_cap`):
    #: петля правки проверяет его перед каждым вызовом писателя — выбран, и модель не
    #: зовётся. Функцией, а не значением: потолок читает настройки при каждой проверке, как
    #: `drafts_cap`. Нет — этап держат общий потолок и потолок черновиков, как до поля.
    own_cap: Callable[[], OwnCap] | None = None
    #: Сколько секунд ждать судью: дольше — `escalate`, как при его ошибке.
    guard_timeout_s: float = 60.0
    on_draft: OnDraft | None = None
    #: Крючок пропуска: черновик `skipped` записан — этапу, которому по пропуску есть что
    #: сделать без письма (продажи: агент понял «хочет говорить» — передать лида). Нет — ничего.
    on_skip: OnDraft | None = None
    #: Сколько раз переписать черновик по замечаниям судьи, прежде чем отдать
    #: человеку.
    max_rewrites: int = 3
    #: Этап на экране настроек агента: кому агент пишет (имя в переключателе) и
    #: что он там делает. Экран строит переключатель по реестру, а не по списку
    #: у себя: новый этап появляется на нём без правки экрана. Пусто — имя этапа.
    title: str = ""
    lead: str = ""
    #: За что человек отклоняет черновик этапа (`REJECT_REASONS` — общий список).
    reject_reasons: tuple[str, ...] = REJECT_REASONS
    #: Только из списка: причина отклонения — пункт `reject_reasons` или
    #: «другое: …» словами, иначе отказ словами (`agent/drafts.reject_draft`, 422).
    #: Калибровка этапа считает отклонения по виду (`agent_drafts.reject_kind`),
    #: не читая слов. У первых двух этапов причина — по-прежнему любыми словами.
    strict_reasons: bool = False


#: Продажи: свой промпт и пин, бриф (ситуация → ход → факты), судья (правила
#: кодом, затем модель), сообщение о черновике в группу продаж и строгий список
#: причин отклонения — частями модуля продаж (`features/sales/agent/parts.py`).
#: Строка собрана всегда — её берут прогон версии на накопленных ответах и тесты, —
#: а в реестр встаёт только по тумблеру `SALES_AGENT_ENABLED`: по умолчанию он
#: выключен, и агент продаж не пишет ни одного черновика, пока владелец его не
#: включит. Автопилот — решение владельца, не здесь.
SALES_STAGE = AgentStage(
    defaults=sales.DEFAULTS,
    price=PriceSide.SELL,
    prompt=sales.PROMPT,
    prompt_version=sales.PROMPT_VERSION,
    model=sales.MODEL,
    usage_operation=sales.DRAFT_OPERATION,
    autopilot=False,
    brief=sales.brief,
    guard=sales.guard,
    guard_operation=sales.JUDGE_OPERATION,
    brief_operation=sales.SITUATION_OPERATION,
    own_cap=sales.cap,
    on_draft=sales.on_draft,
    on_skip=sales.on_skip,
    max_rewrites=sales.MAX_REWRITES,
    title=sales.TITLE,
    lead=sales.LEAD,
    reject_reasons=sales.REJECT_REASONS,
    strict_reasons=True,
)

#: Этапы, на которых агент ведёт переписку. Явным реестром, а не всем
#: `Stage`: новый этап не получает агента молча — без умолчаний и стороны
#: цены экран упал бы на первом чтении, а агент писал бы чужим промптом.
AGENT_STAGES: Mapping[Stage, AgentStage] = MappingProxyType(
    {
        Stage.DONORS: AgentStage(
            defaults=defaults(Stage.DONORS),
            price=PriceSide.BUY,
            title="Донорам",
            lead="Донорам мы покупаем размещение: агент узнаёт цену и условия и торгуется вниз.",
        ),
        Stage.ADVERTISERS: AgentStage(
            defaults=defaults(Stage.ADVERTISERS),
            price=PriceSide.SELL,
            title="Рекламодателям",
            lead="Рекламодателям мы продаём размещение: агент отвечает на вопросы и держит цену.",
            brief=advertiser_brief,
        ),
        **({Stage.SALES: SALES_STAGE} if sales_cfg.AGENT_ENABLED else {}),
    }
)


def agent_operations() -> frozenset[str]:
    """Операции расхода агента всех этапов реестра — черновики, судьи и брифы с
    моделью: их считает свой дневной потолок черновиков (`guarding.drafts_cap`)."""
    found = {
        op
        for parts in AGENT_STAGES.values()
        for op in (parts.usage_operation, parts.guard_operation, parts.brief_operation)
    }
    return frozenset(op for op in found if op)


def agent_stage(stage: Stage) -> AgentStage:
    """Части агента этапа. Этапа нет в реестре — отказ словами."""
    found = AGENT_STAGES.get(stage)
    if found is None:
        raise UnknownAgentStageError(f"На этапе «{stage.value}» агент переписку не ведёт")
    return found
