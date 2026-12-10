"""Вид ответа рекламодателя: модель называет, что человек отвечает на наше первое письмо (01.12.2026).

Правила приёма (`classify.py`) отличают человека от автоответа, отписки и отказа доставки, но что
ответил человек, они не знают: «спасибо, нам не интересно» ждало человека, а снять его можно было
только кнопкой «В отказ» (`lead_refusal.py`). Виды — те, по которым у ответа своё продолжение:
отказ, вопрос о нашей цене или сути предложения, «позже», их прайс (не поняли, что мы предлагаем),
переадресация, интерес, другое. Действуют отказ (`refuses`) и, с 02.12.2026, их прайс и «позже»:
уверенный вид (`sure`) паркует лид — ему пишет система (`reply_kind_pass`, `lead_park.py`);
остальные — метка для человека и основа следующих шагов.

**Путь — как у переадресации (`redirect_ask.py`).** Тот же провайдер и запрос (`shared/llm.post_chat`),
строгая форма JSON, ответ обёрнут как недоверенные данные, адреса и известные имена спрятаны метками
(`letters/masking.py`), модели уходит только написанное человеком. Счёт вызова пишет сам вызов
(операция `OPERATION`).

**Самооценке поверх — свои проверки, и они умеют только отказать.** Отказ ставит код, а не модель:
вид «отказ», уверенность не ниже `REFUSE_CONFIDENCE` и цитата, которая дословно стоит в ответе.
Без любого из трёх ответ ждёт человека, как ждал: ошибочный отказ прятал бы лид. Цитата, которой в
ответе нет, в снимок не идёт — ни выдумка модели, ни пересказ правил.

**Отказ модели — «позже», а не «нет»** (`Read.retry`): сеть, перегрузка, ключ — спросим снова;
ответ не по форме — второй платный вызов того же текста дал бы то же.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any

from backend.config import llm as llm_cfg
from backend.features.replies.redirect_ask import (
    DATA_NOTE,
    LEAKED,
    NO_KEY,
    UNREADABLE,
    MaskedClient,
    squeezed,
)
from backend.shared.llm import content_of, tokens_of

__all__ = [
    "DATA_NOTE",
    "LEAKED",
    "NO_KEY",
    "UNREADABLE",
    "UNSURE",
    "Kind",
    "Read",
    "ReplyKindClient",
    "judged",
]

logger = logging.getLogger(__name__)

TOPIC = "вид ответа рекламодателя"
#: Операция расхода: резерв до вызова и счёт пишет сам вызов (`llm.post_chat`).
OPERATION = "reply_kind"

#: Версия подсказки — меняется при КАЖДОЙ правке `prompts/advertiser_reply.md`: снимок ответа
#: сверяется по ней.
PROMPT_VERSION = "advertiser-reply-v3"
PROMPT_PATH = Path(__file__).with_name("prompts") / "advertiser_reply.md"
SYSTEM = PROMPT_PATH.read_text(encoding="utf-8").strip()

#: Ниже — модель сама не уверена: отказ не ставится, ответ ждёт человека.
REFUSE_CONFIDENCE = 0.9

#: Почему уверенного вида нет (`Read.sure`) — словами снимка: его ждут письмо лиду и автопередача.
UNSURE = (
    "вид ответа не уверенный: нет дословных слов ответа или уверенность ниже "
    f"{round(REFUSE_CONFIDENCE * 100)}%"
)


class Kind(StrEnum):
    """Что человек отвечает на наше первое письмо."""

    REFUSAL = "refusal"
    PRICE_QUESTION = "price_question"
    LATER = "later"
    THEIR_PRICE = "their_price"
    REDIRECT = "redirect"
    INTERESTED = "interested"
    OTHER = "other"


@dataclass(frozen=True, slots=True)
class Read:
    """Что ответила модель — и что из этого следует для кода."""

    #: Вид по модели. Пусто — модель не ответила или ответ не по форме.
    kind: Kind | None = None
    #: Слова ответа, где виден вид, — только если стоят в ответе дословно.
    quote: str | None = None
    confidence: float = 0.0
    #: Отказ ставит код: вид «отказ», уверенность и дословная цитата.
    refuses: bool = False
    #: Почему ответ модели не годится или его нет — словами. Пусто — годится.
    trouble: str | None = None
    #: Модель не ответила (сеть, провайдер, ключ): спросить снова позже.
    retry: bool = False
    tokens: int = 0
    #: Ответ модели с версией подсказки и моделью.
    snapshot: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def of_snapshot(cls, parse: dict[str, Any]) -> Read:
        """Что модель сказала об ответе — из снимка прохода (`ReplyModel.model_parse`), без нового
        вызова: дословная цитата лежит в снимке, только если стояла в ответе (`judged`)."""
        raw = str(parse.get("kind") or "")
        quote = parse.get("quote")
        return cls(
            kind=Kind(raw) if raw in Kind.__members__.values() else None,
            quote=quote if isinstance(quote, str) and quote.strip() else None,
            confidence=_confidence(parse.get("confidence")),
            trouble=parse.get("trouble"),
            snapshot=parse,
        )

    @property
    def sure(self) -> bool:
        """Вид уверенный — как у отказа: вид назван, цитата дословно стоит в ответе, уверенность не
        ниже `REFUSE_CONFIDENCE`. Лид паркует только уверенный вид: письмо системы вместо человека."""
        found = self.kind is not None and self.quote is not None
        return found and self.confidence >= REFUSE_CONFIDENCE


def _confidence(raw: Any) -> float:
    try:
        return min(1.0, max(0.0, float(raw)))
    except (TypeError, ValueError):
        logger.warning("%s: модель не поставила себе оценку уверенности (%r)", TOPIC, raw)
        return 0.0


def judged(content: str, hidden: str, *, model: str, tokens: int = 0) -> Read:
    """Ответ модели — решением кода. `hidden` — текст, который видела модель (с метками)."""
    try:
        form = json.loads(content)
    except ValueError:
        logger.warning("%s: ответ модели не JSON: %s", TOPIC, content[:200])
        return Read(trouble=UNREADABLE, tokens=tokens)
    if not isinstance(form, dict):
        logger.warning("%s: ответ модели не объект JSON: %s", TOPIC, content[:200])
        return Read(trouble=UNREADABLE, tokens=tokens)
    raw_kind = str(form.get("kind") or "").strip()
    snapshot: dict[str, Any] = {"kind": raw_kind, "confidence": form.get("confidence")} | {
        "prompt_version": PROMPT_VERSION,
        "model": model,
    }
    if raw_kind not in Kind.__members__.values():
        return Read(
            trouble=f"модель назвала вид «{raw_kind[:40]}»", tokens=tokens, snapshot=snapshot
        )
    kind = Kind(raw_kind)
    confidence = _confidence(form.get("confidence"))
    quote = form.get("quote")
    found = isinstance(quote, str) and bool(quote.strip()) and squeezed(quote) in squeezed(hidden)
    trouble: str | None = None
    if not found:
        trouble = "модель не привела дословных слов ответа"
    elif kind is Kind.REFUSAL and confidence < REFUSE_CONFIDENCE:
        trouble = f"модель не уверена, что это отказ ({round(confidence * 100)}%)"
    if found:
        snapshot["quote"] = quote
    return Read(
        kind=kind,
        quote=quote if found else None,
        confidence=confidence,
        refuses=kind is Kind.REFUSAL and trouble is None,
        trouble=trouble,
        tokens=tokens,
        snapshot=snapshot,
    )


class ReplyKindClient(MaskedClient):
    """Клиент вида ответа: ключ — общий (`ModelClient`), модель — своя (`LLM_REPLY_KIND_MODEL`);
    запрос — тем же путём, что у переадресации (`redirect_ask.MaskedClient`)."""

    def _default_model(self) -> str:
        return llm_cfg.REPLY_KIND_MODEL

    async def read(self, text: str, *, subject: str, names: Sequence[str]) -> Read:
        """Что человек отвечает. `text` — написанное человеком, `names` — имена, которые модель не
        видит: наше в подписи письма и отправителя из «От кого»."""
        if not self._api_key:
            return Read(trouble=NO_KEY, retry=True)
        asked = await self._masked(
            text, subject=subject, names=names, system=SYSTEM, topic=TOPIC, operation=OPERATION
        )
        if asked.body is None:
            return Read(trouble=asked.trouble, retry=asked.retry)
        body = asked.body
        return judged(
            content_of(body, topic=TOPIC), asked.hidden, model=self._model, tokens=tokens_of(body)
        )
