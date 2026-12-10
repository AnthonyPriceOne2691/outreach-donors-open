"""Карточки писем диалога, которые уходят без человека (02.12.2026): переадресация и письмо лиду —
уточнение предложения или таймер с напоминанием.

Своим модулем: `schemas.py` у потолка длины. Имя переадресации — и из `schemas.py`, как до переезда.
"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel

from backend.features.replies.lead_letter_shown import Shown as LeadShown
from backend.features.replies.lead_park import Kind as LeadKind
from backend.features.replies.lead_park import State as LeadState
from backend.features.replies.redirect_shown import Kind as RedirectKind
from backend.features.replies.redirect_shown import Shown


class RedirectCard(BaseModel):
    """Переадресация в диалоге рекламодателя (`replies/redirect_shown.py`, 16.11.2026): ответ
    назвал другой адрес — что решено и что с письмом на него. Слова — сервера, экран показывает
    их как есть: «Переслали на partners@… по ответу 16.11.2026 — ждём ответа нового адресата»."""

    #: `checking` — проверяем ответ; `waiting` — письмо ждёт отправки; `sent` — переслали;
    #: `bounced` — письмо не дошло; `stopped` — снято; `refused` — не пересылаем (почему — в словах).
    state: RedirectKind
    words: str
    #: Адрес из ответа, дословно. Пусто — ещё не выбран.
    address: str | None = None
    #: Ответ, который назвал адрес.
    reply_id: int
    #: Письмо на этот адрес — оно же в ленте переписки. Пусто — письма нет.
    letter_id: int | None = None
    #: Пометка: адрес не на домене рекламодателя (партнёрская программа на своём).
    note: str | None = None

    @classmethod
    def of(cls, shown: Shown | None) -> RedirectCard | None:
        if shown is None:
            return None
        return cls(
            state=shown.state,
            words=shown.words,
            address=shown.address,
            reply_id=shown.reply_id,
            letter_id=shown.letter_id,
            note=shown.note,
        )


class LeadLetterCard(BaseModel):
    """Письмо лиду без человека в диалоге рекламодателя (`replies/lead_letter_shown.py`,
    02.12.2026): уточнение предложения, таймер «свяжемся позже» с одним напоминанием или переспрос
    пустого ответа — что с ним и почему. Слова — сервера, экран показывает их как есть: «Лид на
    таймере до 09.12 — напоминание ждёт срока»."""

    #: `clarify` — уточнение предложения; `timer` — таймер с напоминанием; `empty` — переспрос
    #: пустого ответа.
    kind: LeadKind
    #: `pending` — ждёт срока; `letter` — письмо ждёт отправки; `sent` — ушло; `expired` — на
    #: напоминание не ответили; `cancelled` — снято; `stopped` — письмо не ушло или не дошло.
    state: LeadState
    words: str
    #: Ответ, по которому лид припаркован: лента показывает строку под ним.
    reply_id: int
    #: Письмо строки — оно же в ленте переписки. Пусто — письма нет.
    letter_id: int | None = None
    #: Срок таймера. У уточнения пусто.
    due_at: datetime | None = None

    @classmethod
    def of(cls, shown: LeadShown | None) -> LeadLetterCard | None:
        if shown is None:
            return None
        return cls(
            kind=shown.kind,
            state=shown.state,
            words=shown.words,
            reply_id=shown.reply_id,
            letter_id=shown.letter_id,
            due_at=shown.due_at,
        )
