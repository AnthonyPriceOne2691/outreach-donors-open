"""Просьба прекратить переписку в собственном тексте отправителя.

Словари дают кандидатов. Проверяем контекст каждого совпадения отдельно,
чтобы отрицание одной просьбы не скрывало другую. Цитата без ответа
не содержит согласия на бессрочную блокировку адреса.
"""

from __future__ import annotations

import re

from backend.features.replies import phrases
from backend.features.replies.quoting import own_text

_SENTENCE = re.compile(r"(?<=[.!?;])\s+")
_NEGATED = re.compile(
    r"\b(?:do\s+not|don['’]?t|never|not|не|не\s+надо|не\s+нужно)"
    r"(?:\s+(?:please|ever|actually|пожалуйста))?[\s,]*$",
    re.I,
)
_DENIED_REQUEST = re.compile(
    r"\b(?:(?:did|do|does|have|has)\s+not|(?:did|do|does|have|has)n['’]?t|never)"
    r"\s+(?:ever\s+)?(?:ask(?:ed)?|request(?:ed)?|want(?:ed)?|intend(?:ed)?)"
    r"\s+(?:(?:you\s+)?to|(?:that\s+)?you(?:\s+should)?)\s+$",
    re.I,
)
_MENTION = re.compile(
    r"\b(?:where|why|what|how|whether|did\s+you|if(?!\s+possible\b)|"
    r"button|link|word|phrase|example|"
    r"кнопк\w*|ссылк\w*|слов[оа]|пример)\b",
    re.I,
)
_RUSSIAN_REQUEST = re.compile(
    r"(?:меня|нас|мой\s+адрес|нашу\s+почту|от\s+(?:вашей\s+)?рассылки|"
    r"от\s+(?:ваших\s+)?писем|из\s+списка)\b",
    re.I,
)
_WORD_COURTESY = re.compile(
    r"^(?:please|bitte|пожалуйста|merci|graag|por\s+favor|per\s+favore|proszę)[\s,]+"
    r"|[\s,]+(?:please|thanks|bitte|пожалуйста|спасибо|merci|svp|por\s+favor|per\s+favore|proszę)$",
    re.I,
)
_QUOTED = re.compile(r"[«“„\x22']\s*$")


def _russian_request(after: str) -> bool:
    """«Отпишите» может означать просьбу сообщить результат."""
    tail = after.strip(" \t\r\n,.!;")
    tail = re.sub(r"^пожалуйста\b[\s,]*", "", tail, flags=re.I)
    return not tail or _RUSSIAN_REQUEST.match(tail) is not None


def _direct_request(match: re.Match[str]) -> bool:
    before = match.string[: match.start()]
    after = match.string[match.end() :]
    if _NEGATED.search(before) or _QUOTED.search(before):
        return False
    if _DENIED_REQUEST.search(before):
        return False
    # Упоминание ссылки в предыдущей части предложения не отменяет просьбу.
    if _MENTION.search(before.rpartition(",")[2]):
        return False
    phrase = " ".join(match.group().casefold().split())
    if phrase == "как отписаться":
        return False
    if phrase == "отпишите":
        return _russian_request(after)
    return True


def _word_only(sentence: str) -> bool:
    """Короткая команда допустима отдельно, в том числе с вежливым обращением."""
    text = sentence.strip(" \t\r\n.!;")
    text = _WORD_COURTESY.sub("", text).strip(" ,")
    if re.fullmatch(r"quero\s+me\s+descadastrar", text, re.I):
        return True
    return phrases.UNSUBSCRIBE_WORD_RE.fullmatch(text) is not None


def _request_in(sentence: str, *, mailing_list: bool) -> bool:
    if any(_direct_request(match) for match in phrases.UNSUBSCRIBE_RE.finditer(sentence)):
        return True
    if mailing_list or phrases.FOOTER_LINE_RE.search(sentence):
        return False
    return _word_only(sentence)


def requested(text: str, *, mailing_list: bool) -> bool:
    """Есть ли самостоятельная просьба в тексте до ограничения длины вызывающим кодом."""
    body = own_text(text)
    return any(_request_in(part, mailing_list=mailing_list) for part in _SENTENCE.split(body))
