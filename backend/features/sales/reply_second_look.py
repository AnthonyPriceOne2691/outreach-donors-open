"""Повторная проверка отказа по собственным словам лида, без модели и базы.

Вопрос или просьба о подробностях требуют внимания человека. Одна лишь
просьба вернуться позже этого не требует. Цитата без ответа остаётся пустой.
"""

from __future__ import annotations

import re

from backend.features.replies.quoting import own_text
from backend.features.sales.agent.reading import without_links

#: Отрицание действует в пределах своей просьбы. После «and» отделяем
#: самостоятельную просьбу или запрет. Перечисление действий с общим
#: отрицанием («do not send and share») оставляем вместе.
_CLAUSE = re.compile(
    r"[.!;,:()\n\u2013\u2014]+|(?<=\s)-(?=\s)|(?<=\?)(?!\?)|\b(?:but|however|instead|yet)\b"
    r"|\band\b(?=\s+(?:do\s+not|don['’]?t|never|no\s+need\s+to|"
    r"please|kindly|(?:can|could|would|will|should|do)\s+(?:you|i|we)|"
    r"(?:i|we)(?:['’]d|\s+would)|what|how)\b)",
    re.I,
)
_NEGATIVE = re.compile(
    r"\b(?:do\s+not|don['’]?t|never|please\s+no|no\s+need\s+to|"
    r"(?:would|could|can|should)\s+you\s+not|rather\s+not|not\s+to)\s+"
    r"(?:please\s+)?(?:send|share|forward|tell|show|give|provide|email|quote|"
    r"explain|let|include|offer|contact|write|call|name)\b",
    re.I,
)
_REQUEST = re.compile(
    r"(?:^|\b(?:please|kindly|also|just|still|then|and|now|you)\s+)"
    r"(?:send|share|forward|provide|email|show|give|tell|explain|quote|let\s+me\s+know|"
    r"name\s+(?:(?:your|the|a)\s+)?(?:(?:best|monthly|hourly)\s+)?(?:prices?|rates?|fees?))\b"
    r"|\b(?:i|we)(?:['’]d|\s+would)\s+like\s+(?:to\s+know|to\s+see|to\s+receive|"
    r"(?:a\s+)?(?:quote|price|estimate|proposal|details|more\s+information))\b"
    r"|\b(?:price|pricing|rates?|details|a\s+quote|more\s+information)\s+please\b",
    re.I,
)
_QUESTION = re.compile(
    r"\b(?:how\s+(?:much|many|long|does|do|can|would)|"
    r"what(?:['’]s|\s+(?:is|are|would|does|do))|"
    r"(?:can|could|would|will|do|did)\s+you|is\s+there|are\s+there)\b",
    re.I,
)


#: Просьба написать позже без вопроса и без указания, что прислать.
_EMAIL_LATER = re.compile(
    r"(?:please\s+|kindly\s+)?email(?:\s+(?:me|us))?(?:\s+again)?\s+"
    r"(?:later|tomorrow|next\s+(?:week|month|quarter|year)|"
    r"in\s+(?:january|february|march|april|may|june|july|august|september|"
    r"october|november|december|(?:a|two|three|\d+)\s+(?:days?|weeks?|months?)))"
    r"(?:\s+please)?",
    re.I,
)


#: Исключаем только целую приветственную фразу, сохраняя вопросы о предложении.
_GREETING = re.compile(
    r"(?:(?:hi|hello|hey)\s+)?how\s+are\s+you(?:\s+doing)?(?:\s+today)?\s*\?+",
    re.I,
)
#: Почтовый клиент может удалить пробел в конце разделителя подписи «-- ».
_SIGNATURE = re.compile(r"^--[^\S\n]*$", re.M)


def _excluded(words: str) -> bool:
    """Приветствие, запрет и просьба вернуться позже не требуют второго взгляда."""
    return bool(
        _GREETING.fullmatch(words) or _NEGATIVE.search(words) or _EMAIL_LATER.fullmatch(words)
    )


def _asks(clause: str) -> bool:
    words = clause.strip()
    if not words or _excluded(words):
        return False
    return "?" in words or bool(_REQUEST.search(words) or _QUESTION.search(words))


def needs_second_look(text: str) -> bool:
    """Есть ли у лида самостоятельный вопрос или просьба о сведениях."""
    own = _SIGNATURE.split(own_text(text), maxsplit=1)[0]
    words = without_links(own.replace("\uff1f", "?").replace("\u061f", "?"))
    # Знак после уточнения в скобках относится к основной фразе.
    # Вопрос внутри скобок сохраняет собственный знак.
    words = re.sub(r"(?<=\w)[ \t]+(\([^()\n]*\))[ \t]*(\?+)", r"\2 \1", words)
    # Перенос внутри отрицательной просьбы не отделяет глагол от отрицания.
    words = _NEGATIVE.sub(lambda match: " ".join(match.group().split()), words)
    return any(_asks(clause) for clause in _CLAUSE.split(words))
