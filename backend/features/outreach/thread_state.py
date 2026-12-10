"""Состояние диалога: его слова, на чём стоят правила, «диалог ли» и правила лида (02.12.2026).

Состояние — первое подошедшее правило (`threads.state_of`); что считать ответом, решает этап: у
донора — цена и её разбор, у продаж — ответ, который ждёт своего разбора (`threads.py`), у
рекламодателя — лид (`lead_rules`). Здесь — то, на чём стоят все правила: слова состояний
(`ThreadState`), что правило читает у письма и ответа (`LetterFacts`, `ReplyFacts`), форма правил
(`Rules`), «переписка — диалог» (`is_answered`) и правила лида. Своим модулем: `threads.py` у
потолка длины. Имена — и из `threads.py`, как до переезда.

**Ответ рекламодателя — лид, а не цена.** Диалог Этапа 2 ждёт человека, пока хоть один ответ не
взят в работу, — новый ответ после взятого снова работа. Последний ответ человек отправил в отказ —
лид в отказе. Последний ответ модель припарковала — лиду пишет система (`replies/lead_park.py`):
«уточнили предложение», «на таймере» или «пустой ответ — переспросили»; человека такой лид не ждёт,
а новый ответ — снова работа.

**Переписка с ответом — диалог** (`is_answered`, 16.11.2026): её показывают «Диалоги», без
ответа — «Ждём ответа» на «Письмах». Диалог — ответил человек (черновик агента, лид, переадресация
бывают только у его ответа) или состояние поставили правила ответа: автоответ с суммой ждёт
разбора, цена из него принята. Очередь, «ждём ответа», «я в отпуске», отказ доставки, отписка
и остановка руками без ответа человека — не диалог.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any, Protocol

from backend.features.core import domain
from backend.features.core.domain import MessageStatus, ReplyKind


class ThreadState(StrEnum):
    """Что видно в списке диалогов. Считается, не хранится."""

    QUEUED = "queued"  # письмо ещё не ушло
    WAITING = "waiting"  # ждём ответа
    REPLIED = "replied"  # ответил человек
    NEEDS_REVIEW = "needs_review"  # ответил, но цену подтверждает человек
    PRICED = "priced"  # из ответа получена цена
    DECLINED = "declined"  # донор ответил: размещений не продаёт
    FREE = "free"  # платных не берёт, гостевой пост — бесплатно
    BOUNCED = "bounced"  # отказ доставки
    UNSUBSCRIBED = "unsubscribed"  # отписался
    STOPPED = "stopped"  # цепочка остановлена руками
    LEAD = "lead"  # ответил рекламодатель — лид ждёт человека
    LEAD_TAKEN = "lead_taken"  # лид взят в работу
    LEAD_REFUSED = "lead_refused"  # лид в отказе: последний ответ человек отправил в отказ
    LEAD_CLARIFIED = "lead_clarified"  # лид — уточнили предложение: письмо системы, ждём ответа
    LEAD_TIMER = "lead_timer"  # лид на таймере: «свяжемся позже» — ждём срок, потом напоминание
    LEAD_EMPTY_ASKED = "lead_empty_asked"  # ответ пришёл пустым — система переспросила, ждём ответа
    SALES_PENDING = "sales_pending"  # ответил лид продаж — ждёт, пока почта их подключит
    RECHECK = "recheck"  # цену перезапросили — ждём ответа донора


class LetterFacts(Protocol):
    """Что правило читает у письма — и только это.

    Карточке переписки письма приходят целиком (`MessageModel`), списку диалогов —
    без темы и тела (`repository.ListedLetter`, аудит 10.10.2026). Правило у обоих одно.
    """

    @property
    def status(self) -> MessageStatus: ...

    @property
    def sent_at(self) -> datetime | None: ...

    #: Читается только у перезапроса цены (`chain.RECHECK_STEP`): после него переписка ждёт.
    @property
    def step(self) -> int: ...


class ReplyFacts(Protocol):
    """Что правило читает у ответа — и только это.

    Карточке ответы приходят целиком (`ReplyModel`), списку и числам меню — без
    текста, адресов и разбора цен (`repository.ListedReply`, аудит 10.10.2026).
    Понадобится правилу новое поле — сначала строка здесь, и mypy покажет выборку
    списка, где его нет: иначе список молча разошёлся бы с карточкой.
    """

    #: Пусто у ответа, ещё не записанного в базу, — так его строят проверки правил.
    @property
    def id(self) -> int | None: ...

    @property
    def kind(self) -> ReplyKind: ...

    @property
    def created_at(self) -> datetime: ...

    #: Читается только у автоответа на письмо донору: в нём ищется сумма (`threads.review_of`).
    @property
    def raw_body(self) -> str: ...

    @property
    def confidence(self) -> float | None: ...

    @property
    def reviewed_at(self) -> datetime | None: ...

    @property
    def decision(self) -> str | None: ...

    @property
    def price_white(self) -> Decimal | None: ...

    @property
    def price_grey(self) -> Decimal | None: ...

    @property
    def currency(self) -> str | None: ...

    @property
    def placement(self) -> str | None: ...

    #: Читается только у ответа продаж: «ждёт ли» и «закрыт ли адрес» (`outcome.sales_review`).
    @property
    def model_parse(self) -> Mapping[str, Any] | None: ...


#: Правило состояния: условие и что оно значит.
Rules = tuple[tuple[bool, ThreadState], ...]

#: Состояния, которые ставят только правила ответа этапа (`threads._answered`): по ним переписка —
#: диалог и без ответа человека. Очередь, ожидание, отказ доставки, отписка, остановка — нет.
ANSWER_STATES = frozenset(
    {
        ThreadState.REPLIED,
        ThreadState.NEEDS_REVIEW,
        ThreadState.PRICED,
        ThreadState.DECLINED,
        ThreadState.FREE,
        ThreadState.LEAD,
        ThreadState.LEAD_TAKEN,
        ThreadState.LEAD_REFUSED,
        ThreadState.LEAD_CLARIFIED,
        ThreadState.LEAD_TIMER,
        ThreadState.LEAD_EMPTY_ASKED,
        ThreadState.SALES_PENDING,
        ThreadState.RECHECK,
    }
)


def is_answered(state: ThreadState, replies: Sequence[ReplyFacts]) -> bool:
    """Переписка — диалог: ответил человек или состояние — ответ (`ANSWER_STATES`). Ответ
    человека — диалог и при отписке после него: переписку с живым ответом ищут в «Диалогах»."""
    return state in ANSWER_STATES or any(r.kind is ReplyKind.HUMAN for r in replies)


def lead_rules(replies: Sequence[ReplyFacts]) -> Rules:
    """Ответ рекламодателя: лид ждёт человека, пока не взят, не в отказе и не у письма системы, —
    чем решён, говорит последний ответ. Слова парковки ставит только модель
    (`replies/lead_decision.py`): «кто решил» правилу не нужен, и список его не читает."""
    human = [r for r in replies if r.kind is ReplyKind.HUMAN]
    last = max(human, key=lambda r: (r.created_at, r.id or 0), default=None)
    said = last.decision if last is not None else None
    return (
        (any(r.reviewed_at is None for r in human), ThreadState.LEAD),
        (said == domain.ReplyDecision.REFUSED, ThreadState.LEAD_REFUSED),
        (said == domain.ReplyDecision.CLARIFIED, ThreadState.LEAD_CLARIFIED),
        (said == domain.ReplyDecision.TIMER, ThreadState.LEAD_TIMER),
        (said == domain.ReplyDecision.EMPTY_ASKED, ThreadState.LEAD_EMPTY_ASKED),
        (bool(human), ThreadState.LEAD_TAKEN),
    )
