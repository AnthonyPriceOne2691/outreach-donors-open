"""Состояние диалога — считается по событиям, а не хранится полем.

Отдельное поле рассинхронизируется с письмами при первом же сбое, и тогда
список врёт именно там, где по нему принимают решения. Поэтому состояние
выводится из того, что произошло: последнего письма и последнего входящего.

Два правила, оплаченные чужим опытом:

**Автоответчик ответом не считается.** «Я в отпуске до понедельника»
не переводит диалог в «ответил» и не останавливает добивки — иначе
половина цепочек оборвётся ни на чём.

**Отказ доставки — тоже не ответ**, но он останавливает цепочку и метит
контакт: продолжать писать на несуществующий адрес значит жечь
репутацию домена отправителя.

**«Ждёт разбора» — состояние, а не пометка.** Ответ человека, из которого
цена не извлеклась уверенно, требует действия: по нему надо принять
решение руками. Показывать такой диалог как «ответил» значит прятать
очередь работы внутри слова, которое звучит как «всё хорошо». Туда же —
автоответ с суммой в валюте (`replies.outcome.AUTO_REPLY_WITH_SUM`):
модель его не разбирала, и без человека цена в нём пропала бы.

**Перекрытый ответ разбора не ждёт** (`superseded_by`): после него донор
назвал цену, и она принята — цена переписки теперь из того ответа. Правило
одно на числа, карточку переписки и подтверждение: экран не зовёт разбирать
перекрытый ответ, а сервер не даёт его подтвердить.

**Последнее слово донора побеждает** (решение Anthony 11.10.2026): принятые
«не продаём» и «бесплатно» перекрывают прежнюю цену так же, как более поздняя
цена, — и у переписки цены больше нет, как и в карточке донора (`donors/price.py`).
Цена, названная после них, снова цена.

**Ответ рекламодателя — лид, а не цена.** Его не разбирают
(`replies.outcome.ADVERTISER_LEAD`), и «ждёт разбора» с формой цены
было бы неправдой: подтверждение цены для него — отказ. Когда лид ждёт
человека, решают правила лида (`thread_state.lead_rules`).

**Ответ лида продаж — своё состояние.** Ни цены, ни лида рекламодателя
в нём нет: его вид разбирает модуль продаж, а ждёт ли ответ человека и почему,
читается из снимка разбора (`replies.outcome.sales_review`). «Ответил человек»
спрятало бы работу за словом «всё хорошо».

**Перезапрос цены снова ставит переписку в ожидание** (`letters/price_recheck.py`,
12.10.2026): цена донора протухла, и мы спросили её заново — пока он не ответил после
перезапроса, переписка «цену перезапросили — ждём ответа», а не «цена получена»
с ценой, по которой Этап 2 уже не идёт. Ответ после перезапроса — снова ответ.

**Слова состояний, что правила читают у писем и ответов, «диалог ли» и правила лида** — в
`thread_state.py` (02.12.2026): этот модуль упёрся в потолок длины.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import assert_never

from backend.features.core.domain import GONE_STATUSES, MessageStatus, ReplyKind, Stage
from backend.features.letters.chain import CHAINABLE, RECHECK_STEP
from backend.features.outreach.thread_state import (
    ANSWER_STATES,
    LetterFacts,
    ReplyFacts,
    Rules,
    ThreadState,
    is_answered,
    lead_rules,
)
from backend.features.replies.extract import PLACEMENT_DECLINES, PLACEMENT_FREE, WITHOUT_PRICE
from backend.features.replies.outcome import (
    AUTO_REPLY_WITH_SUM,
    names_a_sum,
    sales_closed_address,
    sales_review,
    waiting_for_review,
)

#: Слова состояний, что правила читают у писем и ответов, и «диалог ли» живут в `thread_state.py`;
#: их имена — и отсюда, как до переезда.
__all__ = [
    "ANSWER_STATES",
    "RECHECK_UNPRICED",
    "LetterFacts",
    "ReplyFacts",
    "Review",
    "ThreadState",
    "ThreadSummary",
    "asked_again_at",
    "donor_word",
    "is_answered",
    "recheck_unpriced",
    "review_of",
    "settled_answer",
    "settled_price",
    "state_of",
    "summarize",
    "superseded_by",
]


@dataclass(frozen=True, slots=True)
class ThreadSummary:
    """Строка списка диалогов."""

    state: ThreadState
    #: Переписка с ответом — диалог (`is_answered`): «Диалоги» её показывают, «Письма» — нет.
    answered: bool
    messages_sent: int
    last_event_at: datetime | None
    last_reply_at: datetime | None
    price_white: Decimal | None
    price_grey: Decimal | None
    currency: str | None


def _last_at(messages: Sequence[LetterFacts], replies: Sequence[ReplyFacts]) -> datetime | None:
    moments = [m.sent_at for m in messages if m.sent_at is not None]
    moments += [r.created_at for r in replies if r.created_at is not None]
    return max(moments) if moments else None


def state_of(
    statuses: Collection[MessageStatus],
    replies: Sequence[ReplyFacts],
    stage: Stage = Stage.DONORS,
    *,
    asked_at: datetime | None = None,
) -> ThreadState:
    """Первое подошедшее правило и есть состояние.

    Порядок здесь — не деталь реализации, а сама договорённость: отписка
    сильнее ответа, ответ сильнее отказа доставки по старому письму,
    а цена сильнее просто ответа, потому что ради неё всё и затевалось.
    Поэтому правила лежат списком, а не цепочкой `if` — список видно
    целиком и переставить в нём строку значит изменить правило осознанно.

    Что считать ответом, решает этап: у донора — цена и её разбор,
    у рекламодателя — лид, у продаж — ответ, который ждёт своего разбора.

    От писем правилу нужны только статусы — их оно и принимает: числа «Обзора»
    и меню берут из базы статусы писем диалога, а не сами письма (аудит 10.10.2026).
    И время последнего перезапроса цены (`asked_again_at`): после него переписка
    донора снова ждёт ответа.
    """
    kinds = {r.kind for r in replies}
    answered = _answered(replies, stage, asked_at)

    rules: Rules = (
        (ReplyKind.UNSUBSCRIBE in kinds, ThreadState.UNSUBSCRIBED),
        *answered,
        (MessageStatus.BOUNCED in statuses, ThreadState.BOUNCED),
        (MessageStatus.STOPPED in statuses, ThreadState.STOPPED),
        (
            MessageStatus.SENT in statuses or MessageStatus.DELIVERED in statuses,
            ThreadState.WAITING,
        ),
    )
    for matched, state in rules:
        if matched:
            return state
    return ThreadState.QUEUED


def _answered(replies: Sequence[ReplyFacts], stage: Stage, asked_at: datetime | None) -> Rules:
    """Правила ответа — по этапу рассылки, целиком: новый этап — ошибка mypy."""
    match stage:
        case Stage.DONORS:
            return _answer_rules(replies, asked_at)
        case Stage.ADVERTISERS:
            return lead_rules(replies)
        case Stage.SALES:
            human = [r for r in replies if r.kind is ReplyKind.HUMAN]
            closed = any(sales_closed_address(r.model_parse) for r in human)
            waiting = any(review_of(r, stage).waiting for r in human)
            return (
                (closed, ThreadState.UNSUBSCRIBED),
                (waiting, ThreadState.SALES_PENDING),
                (bool(human), ThreadState.REPLIED),
            )
        case _:
            assert_never(stage)


@dataclass(frozen=True, slots=True)
class Review:
    """Ждёт ли ответ человека и почему — одно правило для списка и карточки."""

    waiting: bool
    #: Почему ответ ждёт человека не по уверенности разбора — словами:
    #: автоответ с суммой в валюте, ответ лида продаж. Пусто — обычный ответ.
    reason: str | None = None


def review_of(reply: ReplyFacts, stage: Stage = Stage.DONORS) -> Review:
    """Ждёт ли ответ человека — у донора. У рекламодателя разбора цены нет
    вовсе: его ответ — лид, и сумма в нём — его расход, а не цена. Ответ
    человека в продажах ждёт, пока вид не разобран или путь вида — человек.

    Сумма в автоответе считается по сохранённому тексту и только у
    автоответа: у остальных видов она на ожидание не влияет, а читать
    текст каждого ответа ради списка незачем.
    """
    match stage:
        case Stage.ADVERTISERS:
            return Review(waiting=False)
        case Stage.SALES:
            human = reply.kind is ReplyKind.HUMAN
            waits, why = sales_review(reply.model_parse)
            pending = human and waits and reply.reviewed_at is None
            return Review(waiting=pending, reason=why if human else None)
        case Stage.DONORS:
            pass
        case _:
            assert_never(stage)
    priced = reply.kind is ReplyKind.AUTO_REPLY and names_a_sum(reply.raw_body)
    waiting = waiting_for_review(
        reply.kind, reply.confidence, reviewed=reply.reviewed_at is not None, names_a_sum=priced
    )
    return Review(waiting=waiting, reason=AUTO_REPLY_WITH_SUM if priced else None)


def _answer_rules(replies: Sequence[ReplyFacts], asked_at: datetime | None) -> Rules:
    """Ответ донора: ждёт разбора, цену перезапросили, цена, «не продаём», «бесплатно»,
    просто ответил.

    Цена, «не продаём» и «бесплатно» — по последнему принятому из них (`settled_answer`):
    «не продаём» после цены — уже не цена, цена после «не продаём» — снова цена.
    Перезапрос цены, ушедший после последнего слова донора, — переписка снова ждёт
    донора: цена в ней старше срока, и по ней Этап 2 не идёт. Ответ на перезапрос без
    числа ждёт человека (`recheck_unpriced`), и «цена получена» после перезапроса — только
    цена, названная после него (проверка 12.10.2026: «цена та же» читалась бы старой ценой).
    """
    kinds = {r.kind for r in replies}
    judged = [(r, review_of(r).waiting or recheck_unpriced(r, asked_at)) for r in replies]
    # Перезапрос уходит только в переписку, где донор отвечал (`price_recheck.py`): без его
    # слова переписку держит правило ушедшего письма — «ждём ответа».
    last_word = max((r.created_at for r in replies if donor_word(r)), default=None)
    asked_again = asked_at is not None and last_word is not None and asked_at > last_word
    # Ответ принят, только если его не ждёт человек: иначе диалог с неуверенным
    # разбором выглядел бы законченным, а список диалогов врал бы именно там,
    # где по нему принимают решения. «Не продаём» — законченный ответ, как и
    # цена: работы по нему нет, а в списке он не должен выглядеть как «ответил,
    # что-то непонятное».
    answer = settled_answer(replies)
    priced = answer is not None and _named_price(answer) and _after(answer, asked_at)
    said = None if answer is None or priced else answer.placement
    waiting = any(waits and _later(answer, r) is None for r, waits in judged)

    return (
        # Первым — пока хоть один ответ ждёт человека и не перекрыт: ровно его
        # карточка переписки и зовёт разбирать. До 10.10.2026 «ждёт разбора» стояло
        # после цены, и ответ, пришедший после принятой цены, ждал человека только
        # на экране — меню, список и «Обзор» его не считали (проверка прода 10.10.2026).
        # Ответ, перекрытый принятым, не ждёт — и последнее слово остаётся последним.
        (waiting, ThreadState.NEEDS_REVIEW),
        # Перезапрос — после «ждёт разбора»: работа у человека сильнее ожидания донора.
        # Ответ, пришедший после перезапроса, снимает правило сам — он новее перезапроса.
        (asked_again, ThreadState.RECHECK),
        (priced, ThreadState.PRICED),
        (said == PLACEMENT_DECLINES, ThreadState.DECLINED),
        (said == PLACEMENT_FREE, ThreadState.FREE),
        (ReplyKind.HUMAN in kinds, ThreadState.REPLIED),
    )


#: Почему ответ на перезапрос цены ждёт человека — словами карточки переписки.
RECHECK_UNPRICED = (
    "ответ на перезапрос цены, а числа в нём нет: донор подтвердил прежнюю цену — "
    "«Цена та же»; назвал новую — впишите её"
)


def donor_word(reply: ReplyFacts) -> bool:
    """Ответ — слово донора: письмо человека или подтверждённая человеком цена (и из
    автоответа с суммой). Ему, а не только письму человека, отвечает перезапрос цены."""
    return reply.kind is ReplyKind.HUMAN or (reply.reviewed_at is not None and _named_price(reply))


def recheck_unpriced(reply: ReplyFacts, asked_at: datetime | None) -> bool:
    """Ответ человека на перезапрос цены без числа ждёт человека: «цена та же» или «всё
    по-прежнему» цену не называют, и молча переписка показала бы старую.

    «Не продаём» и «бесплатно» — ответ на вопрос, а не пустота: они не ждут.
    """
    return (
        asked_at is not None
        and reply.kind is ReplyKind.HUMAN
        and reply.created_at > asked_at
        and reply.reviewed_at is None
        and not _named_price(reply)
        and reply.placement not in WITHOUT_PRICE
    )


def _after(reply: ReplyFacts, asked_at: datetime | None) -> bool:
    """Ответ пришёл после перезапроса — или перезапроса не было."""
    return asked_at is None or reply.created_at > asked_at


def _order(reply: ReplyFacts) -> tuple[datetime, int]:
    """Порядок ответов переписки: по времени прихода, при равном — по номеру."""
    return (reply.created_at, reply.id or 0)


def _named_price(reply: ReplyFacts) -> bool:
    return reply.price_white is not None or reply.price_grey is not None


def _later(answer: ReplyFacts | None, reply: ReplyFacts) -> ReplyFacts | None:
    """Принятый ответ переписки (`settled_answer`), если он пришёл позже этого."""
    return answer if answer is not None and _order(reply) < _order(answer) else None


def superseded_by(reply: ReplyFacts, replies: Sequence[ReplyFacts]) -> ReplyFacts | None:
    """Ответ, который перекрыл этот: пришёл позже и принят — с ценой, «не продаём»
    или «бесплатно» (`settled_answer`). Пусто — не перекрыт.

    Перекрытый ответ разбора не ждёт: цена переписки и карточки донора — из более
    позднего ответа, и подтверждение старого записало бы в карточку прежнюю цену
    поверх новой. Проверка прода 10.10.2026: донор назвал одну цену (разбор не уверен),
    следом уточнил другую (уверен, цена в карточке), а карточка переписки звала
    подтвердить первую. С 11.10.2026 так же перекрывают «не продаём» и «бесплатно»:
    последнее слово донора побеждает, и подтверждённая позже первая цена вернула бы
    цену донору, который сказал, что не продаёт. «Спасибо» и «продаём» без цены цены
    не называют и не снимают — неуверенный разбор до них по-прежнему ждёт.
    Цена бывает только у ответа донора: у лида и ответа продаж перекрывать нечем.
    """
    return _later(settled_answer(replies), reply)


def settled_answer(replies: Sequence[ReplyFacts]) -> ReplyFacts | None:
    """Последний принятый ответ на вопрос цены: цена, «не продаём» или «бесплатно».

    Принят — подтверждён человеком или разобран уверенно: так же ответ ложится
    в карточку донора (`replies/repository.store_price`, `record_seller_answer`).
    """
    settled = [
        reply
        for reply in replies
        if (_named_price(reply) or reply.placement in WITHOUT_PRICE)
        and not waiting_for_review(
            reply.kind, reply.confidence, reviewed=reply.reviewed_at is not None
        )
    ]
    return max(settled, key=_order, default=None)


def settled_price(replies: Sequence[ReplyFacts]) -> ReplyFacts | None:
    """Ответ, чья цена — цена переписки: последний принятый ответ (`settled_answer`),
    если в нём цена. «Не продаём» или «бесплатно» после цены — цены у переписки нет,
    как нет её и в карточке донора (решение Anthony 11.10.2026).

    Колонка «Цена» в «Диалогах» с карточкой не расходится. До 06.10.2026 бралась
    первая попавшаяся сумма в любом ответе — даже ждущем человека: в списке
    стояла цена из неподтверждённого ответа, в карточке — из следующего.
    """
    answer = settled_answer(replies)
    return answer if answer is not None and _named_price(answer) else None


def asked_again_at(messages: Sequence[LetterFacts]) -> datetime | None:
    """Когда в переписке последний раз перезапросили цену — письмом, которое ушло и не
    отбилось (`chain.CHAINABLE`): не дошедший перезапрос донор не читал. Пусто — не
    перезапрашивали."""
    return max(
        (
            m.sent_at
            for m in messages
            if m.step == RECHECK_STEP and m.status in CHAINABLE and m.sent_at is not None
        ),
        default=None,
    )


def summarize(
    messages: Sequence[LetterFacts],
    replies: Sequence[ReplyFacts],
    stage: Stage = Stage.DONORS,
) -> ThreadSummary:
    """Свести письма и входящие в одну строку списка."""
    priced = settled_price(replies)
    human = [r for r in replies if r.kind is ReplyKind.HUMAN]
    state = state_of(
        {m.status for m in messages}, replies, stage, asked_at=asked_again_at(messages)
    )
    return ThreadSummary(
        state=state,
        answered=is_answered(state, replies),
        messages_sent=sum(1 for m in messages if m.status in GONE_STATUSES),
        last_event_at=_last_at(messages, replies),
        last_reply_at=max((r.created_at for r in human), default=None),
        price_white=priced.price_white if priced else None,
        price_grey=priced.price_grey if priced else None,
        currency=priced.currency if priced else None,
    )
