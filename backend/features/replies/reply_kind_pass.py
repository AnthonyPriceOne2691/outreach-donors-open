"""Проход вида ответа рекламодателя: ждущие человека ответы людей — модели, отказ ставит код (01.12.2026).

**Что берёт.** Ответы людей в диалогах рекламодателей, которые ждут человека и которые модель ещё не
читала: снимка нет (`replies.model_parse`), решения нет (`reviewed_at`). Снимок пишется каждому
прочитанному — второй раз модель тот же ответ не читает. Модель не ответила (сеть, перегрузка, ключ) —
снимка нет, следующий проход спросит снова. Потолок расхода — проход встаёт до следующего раза.

**Когда отказ не ставится, хотя модель его назвала** (`_held`): в диалоге уже решал человек, мы уже
ответили из окна диалога или ушло письмо на названный адрес, переадресация ждёт своего прохода. Тогда —
только снимок с видом: продолжение у человека. Решал человек — по `lead_decision.decided`: отказ модели
в диалоге — решение, как и было, а парковка лида (ему пишет система) — нет, и отказ нового ответа она
не держит.

**Сначала переадресация, потом вид ответа** (15.12.2026). Ответ, где назван чужой адрес, приём ставит
на разбор переадресации (`lead_redirect.note`), а решает её свой проход (`redirect_jobs`). Модель
читала ответ раньше — уверенный отказ держала «переадресация ждёт своего прохода», и он оставался
висеть, когда переадресация решалась без письма: снимок есть — второй раз ответ не читается. Теперь
переписку, где переадресация ждёт, модель не читает, пока она не решится (`waiting`); выключена
переадресация — строку никто не решит, и ответ читается сразу, как прежде. Отказ, который она уже
удержала, проход доводит по снимку, без нового вызова модели (`settle`): переадресация решилась без
письма, и ничто другое отказ не держит. Писем доводка не ставит — только отказ.

**Отказ модели — как кнопка, но снимаемый.** Те же поля решения, что у «В отказ» (`lead_refusal.refuse`),
ранние ждущие ответы диалога — тем же решением (`cover_earlier`), запись в журнал действий. Кто решил —
`lead_refusal.MODEL_BY`: такой отказ человек снимает «Взять в работу» (`lead_refusal.lift_model_marks`).

**Прайс вне автопередачи и «позже» паркуют лид** (`_park`). Уточнение или таймер — ему пишет
система (`lead_park.park`: строка `lead_letters` и метка модели вида), тем же коммитом, что снимок.
Паркуется, только если всё сразу: рубильник письма включён, текст утверждён, вид уверенный
(`Read.sure`), ответ свежий (`FRESH_HOURS`: хвост, ждавший человека до включения, сам проход не
паркует), в переписке ещё не было уточнения (после него — человек; отказ — в отказ, как всегда) и
такого же письма (второго таймера нет; после таймера уточнение — можно), раньше в переписке никто
не ждёт человека (`lead_park.earlier_waiting`: метка письма спрятала бы ранний вопрос на свой срок), и
правило снятия письма молчит (`lead_letter_held.held`: с сайта позже не отвечали — так ответ и
последний в переписке, — в диалоге не решали, переписку не ведут). Иначе ответ ждёт человека, как
ждал, а в снимке — почему (`letter_held`).

**Интерес, вопрос о цене или предложении, подтверждённый прайс и смешанный запрос** идут через
`_hand`. Прайс, выбранный для передачи, исключается из уточнения до парковки. Рубильник
(
`OUTREACH_LEAD_KOMMO_AUTO` выключен по умолчанию): лид берёт в работу модель тем же путём, что кнопка
(`lead_auto.hand`), задача сделки — после коммита снимка. Держат её те же правила, что отказ (`_held`),
и ранний ждущий ответ (`EARLIER`); в снимке — передан ли (`handed`) и почему нет (`hand_held`).

**Пустой ответ — без модели** (`_empty`, 10.12.2026): без текста и вложений (`empty_reply.found`) —
снимок с отметкой `empty` и строкой «Письмо пришло без текста и вложений», а лид паркуется
переспросом (`lead_park.Kind.EMPTY`): письмо уходит сразу, одно на переписку. Держат его рубильник,
утверждённый текст и свежесть, как у других писем (`_gate`), ранний ждущий ответ и письмо лиду,
которое уже идёт, — тогда диалог решает человек, — и правило снятия письма; второй пустой ответ и
переписка с неанглийским первым письмом рассылки ждут человека (`_empty_held`). Потолок расхода
модели пустой ответ не держит: модель его не читает.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import lead_letters as lead_letters_cfg
from backend.config import outreach as outreach_cfg
from backend.features.access.repository import AccessRepository
from backend.features.core import usage
from backend.features.core.domain import AuditAction, ReplyKind, Stage
from backend.features.core.models.outreach import (
    CampaignModel,
    MessageModel,
    ReplyModel,
    ThreadModel,
)
from backend.features.core.models.redirect import LeadRedirectModel
from backend.features.letters import (
    lead_letter,
    lead_letter_held,
    lead_letter_send,
    lead_letter_texts,
)
from backend.features.letters.chain import ANSWER_STEP, REDIRECT_STEP
from backend.features.letters.redirect_letter import NOT_ADVERTISER, Talk, talk_of
from backend.features.replies import (
    advertiser_reply,
    empty_reply,
    lead_auto,
    lead_decision,
    lead_park,
    lead_redirect,
    lead_refusal,
)
from backend.features.replies.advertiser_reply import UNSURE, Read, ReplyKindClient
from backend.features.replies.html_text import readable
from backend.features.replies.lead_redirect import State
from backend.features.replies.quoting import own_text, written_by_hand
from backend.features.replies.repository import LeadError, ReplyRepository
from backend.shared import llm_spend

logger = logging.getLogger(__name__)

#: Ключ этапа в снимке — как у продаж (`sales/replies.py`): по нему видно, чей это снимок.
SNAPSHOT_STAGE = Stage.ADVERTISERS.value

#: Вид ответа → письмо лиду без человека (`lead_park.py`): их прайс — уточнение, «позже» — таймер.
PARKS: dict[advertiser_reply.Kind, lead_park.Kind] = {
    advertiser_reply.Kind.THEIR_PRICE: lead_park.Kind.CLARIFY,
    advertiser_reply.Kind.LATER: lead_park.Kind.TIMER,
}

#: Почему лид не припаркован, хотя вид ответа ведёт к письму, — словами для снимка.
SWITCHED_OFF = "письмо вида выключено рубильником"
NOT_APPROVED = "текст письма не утверждён"
STALE = "ответ старше {hours} ч: сам проход такой не паркует"
CLARIFIED = "в переписке уже уточняли предложение: дальше решает человек"
TIMED = "в переписке уже был таймер: второго нет"
EARLIER = "раньше в переписке ждёт человека другой ответ: диалог решает человек"
#: Почему пустой ответ ждёт человека, а не переспрос (10.12.2026).
ON_WAY = "в переписке уже идёт письмо лиду: диалог решает человек"
SECOND_EMPTY = "Второй пустой ответ — ждёт человека"
NOT_ENGLISH = "первое письмо рассылки не английское: переспрос по-английски не уходит"
#: Почему отказ модели не ставится: в переписке переадресация ждёт или письмо на названный адрес
#: заведено (`_held`). По этим словам снимка проход доводит отказ, когда она решится без письма.
REDIRECT_WAITS = "переадресация ждёт своего прохода"
#: Отказ доведён по снимку (`settle`) — словами журнала действий.
AFTER_REDIRECT = "после переадресации: она решилась без письма, отказ — по снимку модели"


@dataclass
class Passed:
    """Итог прохода — для строки журнала."""

    read: int = 0
    refused: int = 0
    held: int = 0
    parked: int = 0
    handed: int = 0
    retry: int = 0
    #: Пустых ответов: модель их не читала.
    empty: int = 0
    stopped: str | None = None


def _redirect_in(thread: Any, *states: State) -> Any:
    """Есть ли в переписке `thread` (номер или колонка ответа) строка переадресации в `states`."""
    return exists().where(
        LeadRedirectModel.thread_id == thread, LeadRedirectModel.state.in_(states)
    )


def _advertiser_replies() -> Any:
    """Ответы людей в диалогах рекламодателей, которые ждут человека."""
    return (
        select(ReplyModel)
        .join(ThreadModel, ThreadModel.id == ReplyModel.thread_id)
        .join(CampaignModel, CampaignModel.id == ThreadModel.campaign_id)
        .where(
            CampaignModel.stage == Stage.ADVERTISERS,
            ReplyModel.kind == ReplyKind.HUMAN,
            ReplyModel.reviewed_at.is_(None),
        )
    )


def waiting() -> Any:
    """Ответы людей в диалогах рекламодателей: модель не читала, человек не решал — старые первыми.
    Переписку, где переадресация ждёт своего прохода, модель не читает, пока та не решится; при
    выключенной переадресации строку «ждёт» никто не решит — тогда ответ читается сразу."""
    statement = _advertiser_replies().where(ReplyModel.model_parse.is_(None))
    if lead_redirect.enabled():
        statement = statement.where(~_redirect_in(ReplyModel.thread_id, State.PENDING))
    return statement.order_by(ReplyModel.id)


def settling() -> Any:
    """Ответы, чей уверенный отказ удержала переадресация (`REDIRECT_WAITS` в снимке), а она
    решилась без письма: в переписке ни строки «ждёт», ни письма на названный адрес. Человек по
    ответу не решал — старые первыми."""
    return (
        _advertiser_replies()
        .where(
            ReplyModel.model_parse["held"].astext == REDIRECT_WAITS,
            ~_redirect_in(ReplyModel.thread_id, State.PENDING, State.LETTER),
        )
        .order_by(ReplyModel.id)
    )


async def _held(session: AsyncSession, reply: ReplyModel) -> str | None:
    """Почему отказ модели не ставится, хотя она его назвала. `None` — ставится."""
    thread = reply.thread_id
    decided = exists().where(ReplyModel.thread_id == thread, lead_decision.decided())
    if await session.scalar(select(decided)):
        return "в диалоге уже решал человек"
    answered = exists().where(
        MessageModel.thread_id == thread, MessageModel.step.in_((ANSWER_STEP, REDIRECT_STEP))
    )
    if await session.scalar(select(answered)):
        return "мы уже ответили в переписке"
    if await session.scalar(select(_redirect_in(thread, State.PENDING, State.LETTER))):
        return REDIRECT_WAITS
    return None


def _text(reply: ReplyModel) -> str:
    """Что видит модель — то же, что человек на экране: написанное им, без цитаты нашего письма."""
    text = readable(reply.raw_body)
    return written_by_hand(text) or text


async def _refuse(
    session: AsyncSession, reply: ReplyModel, read: Read, now: datetime, *, settled: bool = False
) -> str | None:
    """Отказ, как кнопка «В отказ», от имени модели. `None` — поставлен; иначе — почему нет словами
    (`LeadError`: ответ успели решить). `settled` — отказ доводит `settle` по снимку: так и в журнале."""
    repository = ReplyRepository(session)
    try:
        await lead_refusal.refuse(repository, reply, by=lead_refusal.MODEL_BY, now=now)
    except LeadError as exc:
        logger.info("вид ответа: ответ №%s — отказ не ставлю: %s", reply.id, exc)
        return str(exc)
    await session.flush()
    await lead_refusal.cover_earlier(session, reply)
    details: dict[str, Any] = {
        "действие": "лид — в отказ: решила модель",
        "слова ответа": read.quote,
        "уверенность": round(read.confidence, 2),
    }
    if settled:
        details["когда"] = AFTER_REDIRECT
    await AccessRepository(session).record(
        AuditAction.LEAD_REFUSED,
        target=f"reply:{reply.id}",
        details=details,
        stage=Stage.ADVERTISERS,
    )
    return None


def _gate(
    kind: lead_park.Kind, read: Read | None, reply: ReplyModel, now: datetime, *, tail: bool
) -> str | None:
    """Почему письмо вида `kind` не ставится по самому ответу и настройкам. `None` — ставится.
    Хвост (`tail`, команда `outreach lead-letters`) свежесть не спрашивает: его берёт человек.
    Пустой ответ модель не читала (`read` пусто) — уверенность не спрашивается."""
    if not lead_letter_send.enabled(kind):
        return SWITCHED_OFF
    if not lead_letter.approved(kind):
        return NOT_APPROVED
    if read is not None and not read.sure:
        return UNSURE
    hours = lead_letters_cfg.FRESH_HOURS
    if not tail and reply.created_at < now - timedelta(hours=hours):
        return STALE.format(hours=hours)
    return None


async def _thread_held(
    session: AsyncSession, reply: ReplyModel, kind: lead_park.Kind
) -> str | None:
    """Почему письмо вида `kind` не ставится по переписке. `None` — ставится. После уточнения —
    ничего: следующий ответ — человеку. Письмо вида одно на переписку: снятый таймер заново не
    ставится, а после таймера уточнение — можно. Раньше ждёт человека другой ответ — тоже ничего:
    диалог решает человек."""
    had = await lead_park.had(session, reply.thread_id)
    if lead_park.Kind.CLARIFY in had:
        return CLARIFIED
    if kind in had:
        return TIMED
    if await lead_park.earlier_waiting(session, reply):
        return EARLIER
    talk = await talk_of(session, reply.id)
    if talk is None:
        return NOT_ADVERTISER
    return await lead_letter_held.held(session, talk)


def _for_kommo(reply: ReplyModel, read: Read) -> bool:
    """Сохраняем путь уточнения прайса при выключенной или недоступной автопередаче."""
    if read.kind is advertiser_reply.Kind.THEIR_PRICE and lead_auto.gate(read) is not None:
        return False
    if read.kind in (advertiser_reply.Kind.PRICE_QUESTION, advertiser_reply.Kind.THEIR_PRICE):
        # В полностью процитированном письме нет собственных слов для решения.
        return lead_auto.leads(read, text=own_text(readable(reply.raw_body)))
    return lead_auto.leads(read)


async def letter_for(
    session: AsyncSession, reply: ReplyModel, read: Read, now: datetime, *, tail: bool = False
) -> tuple[lead_park.Kind | None, str | None]:
    """Какое письмо встанет по ответу — или почему нет (`None`, `None` — вид к письму не ведёт).
    Только чтение: ставит `_park`, а хвост — команда `outreach lead-letters`."""
    kind = PARKS.get(read.kind) if read.kind is not None else None
    if kind is None or (kind is lead_park.Kind.CLARIFY and _for_kommo(reply, read)):
        return None, None
    why = _gate(kind, read, reply, now, tail=tail) or await _thread_held(session, reply, kind)
    return (None, why) if why is not None else (kind, None)


async def _park(
    session: AsyncSession, reply: ReplyModel, read: Read, now: datetime
) -> tuple[str | None, str | None]:
    """Лид — письму системы, если вид ответа к нему ведёт: вид письма словом строки — или почему не
    припаркован (`None`, `None` — вид к письму не ведёт)."""
    kind, why = await letter_for(session, reply, read, now)
    if kind is not None:
        why = await _parked(session, reply, kind, now)
    if why is not None:
        wanted = PARKS.get(read.kind) if read.kind is not None else None
        logger.info("вид ответа: ответ №%s — лид не паркую (%s): %s", reply.id, wanted, why)
        return None, why
    if kind is None:
        return None, None
    logger.info("вид ответа: ответ №%s — лид припаркован: %s", reply.id, kind.value)
    return kind.value, None


async def _parked(
    session: AsyncSession, reply: ReplyModel, kind: lead_park.Kind, now: datetime
) -> str | None:
    """Припарковать (`lead_park.park`). `None` — припаркован; ответ успели решить — почему."""
    try:
        await lead_park.park(session, reply, kind, now=now)
    except LeadError as exc:
        logger.info("вид ответа: ответ №%s — решили, пока модель читала: %s", reply.id, exc)
        return str(exc)
    return None


async def _hand(
    session: AsyncSession, reply: ReplyModel, read: Read, now: datetime
) -> tuple[lead_auto.Handed | None, str | None]:
    """Лид — в Kommo без человека, если вид ответа к этому ведёт (`lead_auto`): взят — строка
    передачи, задача — после коммита; нет — почему. `(None, None)` — вид к передаче не ведёт."""
    if not _for_kommo(reply, read):
        return None, None
    why = lead_auto.gate(read) or await _held(session, reply)
    if why is None and await lead_park.earlier_waiting(session, reply):
        why = EARLIER
    if why is None:
        handed, why = await lead_auto.hand(session, reply, read, now=now)
        if handed is not None:
            logger.info(
                "вид ответа: ответ №%s — лид взят моделью, сделка Kommo — в очередь", reply.id
            )
            return handed, None
    logger.info("вид ответа: ответ №%s — лид в Kommo без человека не передаю: %s", reply.id, why)
    return None, why


async def _english(session: AsyncSession, talk: Talk) -> bool:
    """Английское ли первое письмо рассылки переписки (`lead_letter_texts.english`)."""
    stored = await session.scalar(
        select(CampaignModel.letter_template).where(CampaignModel.id == talk.thread.campaign_id)
    )
    return lead_letter_texts.english(stored)


async def _empty_held(session: AsyncSession, reply: ReplyModel) -> str | None:
    """Почему переспрос пустого ответа не ставится по переписке. `None` — ставится. Раньше ждёт
    человека другой ответ или письмо лиду уже идёт — диалог решает человек; переспрос уже был —
    второй пустой ответ ждёт человека, как и ответ, чьё письмо снял бы проход (`held`), и переписка
    с неанглийским первым письмом рассылки."""
    if await lead_park.earlier_waiting(session, reply):
        return EARLIER
    if await lead_park.on_way(session, reply.thread_id):
        return ON_WAY
    if lead_park.Kind.EMPTY in await lead_park.had(session, reply.thread_id):
        return SECOND_EMPTY
    talk = await talk_of(session, reply.id)
    if talk is None:
        return NOT_ADVERTISER
    why = await lead_letter_held.held(session, talk)
    if why is None and not await _english(session, talk):
        why = NOT_ENGLISH
    return why


async def _empty(session: AsyncSession, reply: ReplyModel, now: datetime, passed: Passed) -> bool:
    """Пустой ответ (`empty_reply.found`) — без модели: снимок со строкой и переспрос, если его
    ничто не держит (`_gate`, `_empty_held`). Ложь — ответ не пустой, его читает модель."""
    if not await empty_reply.found(session, reply):
        return False
    kind = lead_park.Kind.EMPTY
    why = _gate(kind, None, reply, now, tail=False) or await _empty_held(session, reply)
    if why is None:
        why = await _parked(session, reply, kind, now)
    passed.empty += 1
    passed.parked += int(why is None)
    reply.model_parse = {
        "stage": SNAPSHOT_STAGE,
        "empty": True,
        "line": empty_reply.LINE,
        "letter": kind.value if why is None else None,
        "letter_held": why,
    }
    await session.commit()
    logger.info("вид ответа: ответ №%s пустой — %s", reply.id, why or "переспрос припаркован")
    return True


async def _one(
    session: AsyncSession, client: ReplyKindClient, reply: ReplyModel, now: datetime, passed: Passed
) -> None:
    if await _empty(session, reply, now, passed):
        return
    await usage.ensure_llm_within_cap(session)
    names = (outreach_cfg.SENDER_NAME, reply.from_name or "")
    with llm_spend.scope(stage=SNAPSHOT_STAGE):
        read = await client.read(_text(reply), subject=reply.subject or "", names=names)
    if read.retry:
        passed.retry += 1
        logger.info(
            "вид ответа: ответ №%s — модель не ответила (%s), спрошу снова", reply.id, read.trouble
        )
        return
    passed.read += 1
    held = await _held(session, reply) if read.refuses else None
    refused = read.refuses and held is None and await _refuse(session, reply, read, now) is None
    letter, letter_held = await _park(session, reply, read, now)
    handed, hand_held = await _hand(session, reply, read, now)
    passed.held += int(held is not None)
    passed.refused += int(refused)
    passed.parked += int(letter is not None)
    passed.handed += int(handed is not None)
    reply.model_parse = {
        "stage": SNAPSHOT_STAGE,
        **read.snapshot,
        "trouble": read.trouble,
        "refused": refused,
        "held": held,
        "letter": letter,
        "letter_held": letter_held,
        "handed": handed is not None,
        "hand_held": hand_held,
    }
    await session.commit()
    await lead_auto.queue_after(handed)


async def _settled(
    session: AsyncSession, reply: ReplyModel, read: Read, now: datetime
) -> str | None:
    """Отказ по снимку, если он уверенный и его не держит ничто другое (`_held`). `None` — поставлен,
    иначе — почему нет."""
    sure = read.kind is advertiser_reply.Kind.REFUSAL and read.sure and read.trouble is None
    held = await _held(session, reply) if sure else UNSURE
    return held or await _refuse(session, reply, read, now, settled=True)


async def settle(session: AsyncSession, *, now: datetime, limit: int) -> int:
    """Довести до `limit` отказов, которые удержала переадресация (`settling`): по снимку, без вызова
    модели, каждый ответ своей фиксацией. Не поставлен — в снимке новая причина, и ответ больше не
    берётся. Сколько в отказе."""
    refused = 0
    for reply in list(await session.scalars(settling().limit(limit))):
        parse = dict(reply.model_parse or {})
        held = await _settled(session, reply, Read.of_snapshot(parse), now)
        parse.update(refused=held is None, held=held)
        if held is None:
            refused += 1
            parse["settled_at"] = now.isoformat()
        reply.model_parse = parse
        await session.commit()
        logger.info(
            "вид ответа: ответ №%s — переадресация решилась: %s",
            reply.id,
            "отказ по снимку" if held is None else f"отказ не ставлю: {held}",
        )
    return refused


async def run(
    session: AsyncSession, client: ReplyKindClient, *, now: datetime, limit: int
) -> Passed:
    """Один проход: до `limit` ждущих ответов — каждый своей фиксацией. Потолок расхода модели
    проверяется перед каждым ответом, который читает модель (`_one`): пустой ответ её не зовёт."""
    passed = Passed()
    replies = list(await session.scalars(waiting().limit(limit)))
    for reply in replies:
        try:
            await _one(session, client, reply, now, passed)
        except usage.LlmCapExceededError as exc:
            # Откатывать нечего: отказ и парковка — до записи снимка, резерв пишет свой сеанс учёта.
            passed.stopped = str(exc)
            logger.warning("вид ответа: стоп на потолке расхода модели — %s", exc)
            break
    return passed
