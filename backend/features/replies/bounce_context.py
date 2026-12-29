"""Контекст уведомлений о недоставке и недействующих почтовых адресах."""

from __future__ import annotations

import re

from backend.features.replies import phrases

_REPLY_PREFIX = re.compile(
    r"^\s*(?:re|aw|sv|vs|antw|odp|r|отв|fw|fwd|wg|tr|пер)"
    r"\s*(?:\[\d+\]|\(\d+\))?\s*[:：]",
    re.I,
)
_MAILBOX = re.compile(
    r"\b(?:mailbox|inbox|e-?mail|address|account|messages?|recipient|"
    r"postfach|postkorb|adresse|posteingang|bo[iî]te|courriel|"
    r"buzón|correo|dirección|casella|indirizzo|caixa|endereço|"
    r"postvak|mailadres|adres|skrzynk\w*|poczt\w*|wiadomoś\w*|"
    r"ящик|ящики|адрес|адреса|почта|письмо|письма|сообщение|сообщения)\b",
    re.I,
)
_DEPARTURE = re.compile(
    r"\b(?:no\s+longer\s+(?:with|at|employed|working|part\s+of|works?)|"
    r"(?:has|have)\s+left|im\s+unternehmen|für\s+uns\s+tätig|bei\s+uns|verlassen|"
    r"fait\s+plus\s+partie|travaille\s+plus|quitté|trabaja|forma\s+parte|dejado|"
    r"fa\s+più\s+parte|lavora|lasciato|faz\s+mais\s+parte|trabalha|deixou|"
    r"in\s+dienst|werkt\s+niet\s+meer|verlaten|pracuje|pracownikiem|"
    r"zatrudnion\w*|odszedł|odeszła|уволился|уволилась|сотрудни\w*)\b",
    re.I,
)
_CLAUSE = re.compile(r"[.!?;,]|\b(?:but|and|но|а|и)\b", re.I)
_OTHER_OBJECT = re.compile(
    r"\b(?:pages?|websites?|sites?|links?|portals?|forms?|settings|profiles?|"
    r"articles?|documents?|subscriptions?|services?|страниц\w*|сайт\w*|"
    r"ссылк\w*|настройк\w*|форм[аыу]|профил\w*|стать[яию]|подписк\w*)\b",
    re.I,
)


def notification_subject(subject: str) -> bool:
    """Без признаков почтового сервера принимаем только исходную тему уведомления."""
    return _REPLY_PREFIX.match(subject) is None and bool(
        phrases.BOUNCE_SUBJECT_RE.match(subject.lstrip())
    )


def _about_mailbox(match: re.Match[str]) -> bool:
    """Ищем объект перед признаком или в самом признаке закрытия ящика."""
    start = max(0, match.start() - 100)
    context = _CLAUSE.split(match.string[start : match.start()])[-1]
    nearest = _OTHER_OBJECT.split(context)[-1]
    return _MAILBOX.search(nearest + match.group()) is not None


def dead_mailbox(body: str, *, no_reply: bool) -> bool:
    """Уход сотрудника самодостаточен. Неактивность требует упоминания почты."""
    for match in phrases.NO_LONGER_RE.finditer(body):
        if _DEPARTURE.search(match.group()) or _about_mailbox(match):
            return True
    return not no_reply and any(_about_mailbox(m) for m in phrases.NOT_READ_RE.finditer(body))
