"""Границы телефонных номеров, добавочные и метки факса в собственном тексте лида."""

from __future__ import annotations

import re

_EXTENSION = re.compile(
    r"[ \t]*(?:ext(?:ension)?\.?|доб(?:авочный)?\.?|x|х|#)[ \t]*:?[ \t]*\d{1,6}(?!\d)",
    re.I,
)
_END_EXTENSION = re.compile(_EXTENSION.pattern + r"\Z", re.I)
_FAX_WORD = r"(?:fax|facsimile|telefax|факс)"
_FAX_BEFORE = re.compile(rf"\b{_FAX_WORD}\b[\s.:#–—-]*$", re.I)
_FAX_AFTER = re.compile(
    rf"[ \t]*(?:\([ \t]*{_FAX_WORD}[ \t]*\)|{_FAX_WORD}\b(?=[ \t]*(?:$|[.,;|/\n])))",
    re.I,
)
_BREAK = re.compile(r"[,;|\n]+|\s*/\s*|\s+(?=\+)")
_SEPARATOR = r"[ \-‐‑‒–—.()\[\]]"


def without_extension(value: str) -> str:
    """Основной номер без завершающего добавочного."""
    return _END_EXTENSION.sub("", value)


def _digit_count(value: str) -> int:
    return sum(char.isdecimal() for char in value)


def parts(item: str) -> tuple[str, ...]:
    """Делим запись только там, где получаются самостоятельные номера."""
    pieces = tuple(part.strip() for part in _BREAK.split(item))
    if len(pieces) > 1 and all(_digit_count(without_extension(part)) >= 7 for part in pieces):
        return pieces
    return (item,)


def whole_matches(phone: str, text: str) -> list[re.Match[str]]:
    """У целого номера не потеряны начальный плюс, код города или последние цифры."""
    left = r"(?<![\d+])" if phone.startswith("+") else rf"(?<![\d+])(?<![\d+]{_SEPARATOR})"
    pattern = rf"{left}{re.escape(phone)}(?!\d)(?!{_SEPARATOR}\d)"
    return [match for match in re.finditer(pattern, text) if _slash_boundary(match)]


def _short_prefix(before: str) -> bool:
    """У соседнего номера считаем цифры до добавочного, сохраняя проверку кода города."""
    previous = without_extension(before[:-1].rstrip())
    number = re.search(r"[\d ().-]+$", previous)
    return number is not None and _digit_count(number.group()) < 7


def _slash_boundary(match: re.Match[str]) -> bool:
    before = match.string[max(0, match.start() - 128) : match.start()].rstrip(" \t")
    after = match.string[match.end() : match.end() + 128].lstrip(" \t")
    if before.endswith("/") and _short_prefix(before):
        return False
    if after.startswith("/"):
        following = re.match(r"\+?[\d ().-]+", after[1:].lstrip())
        if following and _digit_count(following.group()) < 7:
            return False
    return True


def contact_number(match: re.Match[str]) -> str | None:
    """Метка факса относится к одному вхождению, добавочный берём из того же места."""
    text = match.string
    if _FAX_BEFORE.search(text[max(0, match.start() - 48) : match.start()]):
        return None
    extension = _EXTENSION.match(text, match.end())
    end = extension.end() if extension else match.end()
    if _FAX_AFTER.match(text, end):
        return None
    return text[match.start() : end]
