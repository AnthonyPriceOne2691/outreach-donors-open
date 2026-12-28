"""Автопередача лида рекламодателя в Kommo по виду ответа — без человека (07.12.2026).

Кнопка «Взять в работу» берёт лид и заводит сделку (`lead_kommo/handoff.start`). Уверенный «интерес»
модели (`advertiser_reply.Read.sure`) делает то же сам: проход вида ответа (`reply_kind_pass._hand`)
берёт лид в работу от имени модели (`lead_decision.MODEL_BY`) и ставит задачу сделки после своего
коммита. Путь сделки — тот же, что у кнопки: строка `lead_kommo` (одна на переписку,
`uq_lead_kommo_thread`), задача очереди продаж, повтор — проход reaper.

**Выключена по умолчанию** (`OUTREACH_LEAD_KOMMO_AUTO`, `config/reply_kind.py`), и без тега сделки
(`OUTREACH_LEAD_KOMMO_TAG`) не уходит ничего. Кроме интереса (`KINDS`), передаём подтверждённый
вопрос о цене или предложении, тариф рекламодателя и смешанный запрос. Для ценовых видов проверяем
цитату модели по собственным словам автора. Вопрос в процитированном письме решения не даёт.

**Когда не передаёт, хотя модель назвала интерес**, — ответ ждёт человека, как ждал, а в снимке —
почему (`hand_held`): рубильник выключен, тега нет, вид не уверенный; в диалоге решал человек, мы уже
ответили, ждёт переадресация или раньше ждёт другой ответ (`reply_kind_pass`); по переписке уже есть
запись Kommo — вторая сделка не заводится; ответ успели решить, пока модель читала.

**Лид, взятый моделью, человек перебирает «Взять в работу»** (`lead_refusal.lift_model_marks`): его
решение встаёт поверх, вторая сделка не заводится. Вебхук CRM (`OUTREACH_LEAD_WEBHOOK_URL`)
автопередача не зовёт: её путь — Kommo.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import reply_kind as cfg
from backend.features.access.repository import AccessRepository
from backend.features.core.domain import AuditAction, Stage
from backend.features.core.models.outreach import ReplyModel
from backend.features.lead_kommo import handoff, jobs
from backend.features.replies import lead_refusal
from backend.features.replies.advertiser_reply import UNSURE, Kind, Read
from backend.features.replies.lead_decision import MODEL_BY
from backend.features.replies.repository import LeadError, ReplyRepository

__all__ = [
    "IN_KOMMO",
    "KINDS",
    "KOMMO_OFF",
    "SWITCHED_OFF",
    "Handed",
    "gate",
    "hand",
    "leads",
    "queue_after",
]

logger = logging.getLogger(__name__)

#: Виды, которым не нужна дополнительная проверка темы вопроса.
KINDS = frozenset({Kind.INTERESTED})

_PLACEMENT = (
    r"(?:(?:a|an|the|this|your) )?"
    r"(?:placement|sponsored (?:post|article)|guest post|link insertion|publication|offer|proposal)"
)
_PRICE = r"(?:price|price list|pricing|cost|fees?|rates?|rate card)"
_PRICE_QUESTION = re.compile(
    rf"(?:(?:what(?: is| are|'s| would be) (?:the|your) {_PRICE}|how much do you charge)"
    rf"(?: (?:for|of) {_PLACEMENT})?"
    rf"|how much (?:does|would|will) (?:{_PLACEMENT}|it) cost"
    rf"|(?:can|could|would) you (?:please )?(?:send|share|tell|give) (?:me |us )?"
    rf"(?:the|your) {_PRICE}(?: for {_PLACEMENT})?"
    r"|сколько (?:стоит|будет стоить) (?:у вас )?(?:такое |это |ваше )?"
    r"(?:размещение|публикация|статья|реклама|пост|размещение ссылки|размещение статьи)"
    r"|(?:какая|какова) (?:у вас |ваша )?(?:цена|стоимость)"
    r"(?: (?:на |за )?(?:размещение|публикацию|пост|статью|размещения|публикации|статьи))?"
    r"|можете (?:ли вы )?(?:прислать|отправить) (?:ваш )?прайс(?:-лист)?)"
)
_OFFER_QUESTION = re.compile(
    r"(?:what (?:exactly )?(?:are you (?:offering|proposing)|do you (?:offer|propose))"
    r"|what (?:exactly )?(?:does (?:your|the|this) (?:offer|proposal) (?:include|involve|mean)"
    r"|is included in (?:your|the|this) (?:offer|proposal))"
    r"|what (?:is|are) (?:the (?:details|terms|essence) of )?(?:your|the|this) "
    r"(?:offer|proposal)(?: about)?"
    r"|how does (?:your|the|this) (?:offer|proposal) work"
    r"|(?:can|could|would) you (?:please )?(?:explain|clarify|describe) "
    r"(?:(?:your|the|this) (?:offer|proposal)|what you are (?:offering|proposing))"
    r"(?: in (?:more )?detail)?"
    r"|что (?:именно )?вы (?:нам )?предлагаете"
    r"|в ч[её]м (?:заключается )?(?:суть )?(?:вашего предложения|ваше предложение)"
    r"|что (?:именно )?входит в (?:ваше |это )?предложение"
    r"|можете (?:ли вы )?(?:пояснить|уточнить|объяснить) (?:суть вашего предложения|"
    r"ваше предложение|что (?:именно )?вы предлагаете))"
)
_AMOUNT = r"\d{1,9}(?:[.,]\d{1,2})?"
_CURRENCY = r"(?:[$€£₽]|usd|eur|gbp|rub|руб(?:лей|ля|ль)?)"
_RATE = re.compile(rf"(?:{_CURRENCY} *{_AMOUNT}|{_AMOUNT} *{_CURRENCY})")
_RATE_CARD = re.compile(
    rf"(?:(?:(?:our|my) )?(?:{_PRICE}|{_PLACEMENT})(?: (?:for|of) {_PLACEMENT})?"
    r"|we charge|(?:наш[аи]? )?(?:прайс(?:-лист)?|цена|тариф|стоимость|размещение|публикация)"
    r"(?: (?:за )?(?:размещение|размещения|публикацию|публикации|пост|статью))?)"
    rf"(?: is| are| costs)? *(?:[:—–-] *)?{_RATE.pattern}"
    rf"(?: (?:per|for) {_PLACEMENT}| за (?:размещение|публикацию|статью|пост))?"
)
_CONFLICT = re.compile(
    r"\b(?:not interested|no longer interested|no(?:\s*,\s*|\s+)thank(?:s|\s+you)|"
    r"unsubscribe|do not contact|не интересует|не заинтересованы|не пишите|отпишите)\b"
)

SWITCHED_OFF = "автопередача в Kommo выключена рубильником"
KOMMO_OFF = "передача лидов в Kommo не включена: тег сделки не задан"
IN_KOMMO = "по переписке уже есть запись Kommo — {words}"
#: Что пишет журнал действий: кто решил — модель, а не нажатие.
ACTION = "лид взят в работу и передаётся в Kommo: решила модель"


@dataclass(frozen=True, slots=True)
class Handed:
    """Лид взят моделью: строка передачи, задачу которой ставят после коммита прохода."""

    row_id: int


def _question_parts(parts: list[str]) -> Iterator[str]:
    """Сохраняем вопрос с переносами строк, в том числе после нескольких строк прайса."""
    for part in parts:
        yield part
        if "\n" not in part:
            continue
        lines = part.splitlines()
        yield from lines
        yield from _after_rates(lines)


def _after_rates(lines: list[str]) -> Iterator[str]:
    """Собрать многострочный вопрос после последней строки с суммой."""
    start = 0
    for index, line in enumerate(lines, start=1):
        if _RATE.search(line):
            start = index
    if start and len(lines) - start > 1:
        yield " ".join(lines[start:])


def _confirmed_question(sentence: str, evidence: str, *, quoted_rate: bool) -> bool:
    """В смешанном ответе модель может процитировать тариф перед вопросом."""
    if not sentence.endswith("?"):
        return False
    question = _without_tariff(sentence[:-1].strip())
    if not (_PRICE_QUESTION.fullmatch(question) or _OFFER_QUESTION.fullmatch(question)):
        return False
    return quoted_rate or _quoted_question(question, evidence)


def _without_tariff(question: str) -> str:
    # Последняя запятая отделяет вопрос от тарифа и сохраняет дробную часть суммы.
    tariff, comma, tail = question.rpartition(",")
    if comma and _RATE_CARD.fullmatch(tariff.rstrip()):
        return tail.lstrip()
    return question


def _quoted_question(question: str, evidence: str) -> bool:
    words = evidence.removesuffix("?").strip()
    return question in evidence or (len(words.split()) >= 2 and words in question)


def _author_evidence(body: str, evidence: str) -> bool:
    normalized = " ".join(body.split())
    return bool(evidence) and evidence in normalized and not _CONFLICT.search(normalized)


def _quoted_tariff(sentence: str, evidence: str) -> bool:
    tariff = sentence.rstrip(".!")
    if not _RATE_CARD.fullmatch(tariff):
        return False
    return evidence.rstrip(".!") in sentence or tariff in evidence


def _price_sentences(body: str) -> Iterator[str]:
    parts = re.split(r"(?<=[.!?;])\s+|\n[^\S\n]*\n+", body)
    for part in _question_parts(parts):
        sentence = " ".join(part.split())
        yield re.sub(r"^(?:hi|hello|здравствуйте|добрый день)[,!] +", "", sentence)


def _matches_price(body: str, evidence: str, *, quoted_rate: bool, standalone: bool) -> bool:
    for sentence in _price_sentences(body):
        if _confirmed_question(sentence, evidence, quoted_rate=quoted_rate):
            return True
        if standalone and _quoted_tariff(sentence, evidence):
            return True
    return False


def _price_lead(text: str, quote: str, kind: Kind) -> bool:
    """Проверяем цитату по тексту автора и ищем законченную фразу о предложении или тарифе."""
    body = text.casefold()
    evidence = " ".join(quote.casefold().split())
    if not _author_evidence(body, evidence):
        return False
    quoted_rate = _RATE.search(evidence) is not None
    standalone = kind is Kind.THEIR_PRICE and quoted_rate and "?" not in body
    return _matches_price(body, evidence, quoted_rate=quoted_rate, standalone=standalone)


def _price_quote(read: Read) -> str | None:
    if not read.quote or read.trouble or read.retry or read.refuses:
        return None
    return read.quote


def leads(read: Read, *, text: str | None = None) -> bool:
    """Для ценовых видов проход передаёт собственный текст автора, включая пустую строку."""
    if read.kind in KINDS:
        return True
    if read.kind not in (Kind.PRICE_QUESTION, Kind.THEIR_PRICE):
        return False
    quote = _price_quote(read)
    if quote is None:
        return False
    return _price_lead(quote if text is None else text, quote, read.kind)


def gate(read: Read) -> str | None:
    """Почему автопередачи нет по настройкам и самому ответу. `None` — есть."""
    if not cfg.LEAD_KOMMO_AUTO:
        return SWITCHED_OFF
    if not handoff.enabled():
        return KOMMO_OFF
    if not read.sure:
        return UNSURE
    return None


async def hand(
    session: AsyncSession, reply: ReplyModel, read: Read, *, now: datetime
) -> tuple[Handed | None, str | None]:
    """Взять лид в работу от имени модели и завести строку сделки — как кнопка, тем же путём.
    Не коммитит: коммит — у прохода, задача — после него. `(Handed, None)` — взят; `(None,
    почему)` — нет, ответ ждёт человека."""
    if reply.thread_id is None:
        return None, "ответ без переписки"
    found = await handoff.of_thread(session, reply.thread_id)
    if found is not None:
        return None, IN_KOMMO.format(words=handoff.said(found))
    try:
        await ReplyRepository(session).take_lead(reply, by=MODEL_BY, now=now)
    except LeadError as exc:
        logger.info("автопередача: ответ №%s решили, пока модель читала: %s", reply.id, exc)
        return None, str(exc)
    await session.flush()
    await lead_refusal.cover_earlier(session, reply)
    await AccessRepository(session).record(
        AuditAction.LEAD_TAKEN,
        target=f"reply:{reply.id}",
        details={
            "действие": ACTION,
            "слова ответа": read.quote,
            "уверенность": round(read.confidence, 2),
        },
        stage=Stage.ADVERTISERS,
    )
    row = await handoff.start(session, reply, by=MODEL_BY, now=now)
    if row is None:
        # Не бывает: тег проверен в `gate`, переписка — выше. Взятый без строки сделки лид ушёл бы
        # из «ждут человека» мимо Kommo — проход падает, и коммита нет.
        raise RuntimeError(f"ответ №{reply.id}: {KOMMO_OFF}")
    return Handed(row_id=row.id), None


async def queue_after(handed: Handed | None) -> None:
    """После коммита прохода — задача сделки взятого моделью лида. Очередь не ответила — не отказ:
    строка закоммичена, её возьмёт круг повторов (`lead_kommo/jobs.queue_soon`)."""
    if handed is not None:
        await jobs.queue_soon(handed.row_id)
