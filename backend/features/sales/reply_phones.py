"""Границы телефонных номеров, добавочные и метки факса в собственном тексте лида."""

from __future__ import annotations

import re

#: Основной номер содержит от семи до пятнадцати цифр без добавочного.
PHONE_DIGITS = range(7, 16)
_SEP = r"[\s\-‐‑‒–—./()\[\]]"
_PHONE = re.compile(rf"\+?(?:\d|{_SEP})+")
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
_BREAK = re.compile(r"[,;|\n]+")
_NUMBER_BREAK = re.compile(r"\s*/\s*|\s+(?=\+)")
_SEPARATOR = r"[ \-‐‑‒–—.()\[\]]"
_NUMBER_BEFORE = re.compile(rf"[\d+]{_SEPARATOR}*\Z")
_NUMBER_AFTER = re.compile(rf"{_SEPARATOR}*\d")
#: После точки начинается новая фраза, после тире может стоять время звонка.
_NEXT_PHRASE = re.compile(
    r"(?:\.[ \t]+\d|[ \t]+[-–—][ \t]+(?:0?[1-9]|1[0-2])(?::[0-5]\d)?[ \t]*[ap]\.?m\b)",
    re.I,
)


def without_extension(value: str) -> str:
    """Основной номер без завершающего добавочного."""
    return _END_EXTENSION.sub("", value)


def _digit_count(value: str) -> int:
    return sum(char.isdecimal() for char in value)


def parts(item: str) -> tuple[str, ...]:
    """Код города через косую черту сохраняется внутри своей записи."""
    entries = _BREAK.split(item)
    return tuple(number for entry in entries for number in _numbers_in_entry(entry.strip()))


def _numbers_in_entry(entry: str) -> tuple[str, ...]:
    """Черта разделяет телефоны, только если с обеих сторон самостоятельные номера."""
    pieces = tuple(part.strip() for part in _NUMBER_BREAK.split(entry))
    if len(pieces) > 1 and all(_digit_count(without_extension(part)) >= 7 for part in pieces):
        return pieces
    return (entry,)


def checked_phone(phone: str, text: str) -> tuple[str, str | None]:
    """Проверяем основной номер и привязываем добавочный к тому же вхождению."""
    base = without_extension(phone)
    why = _not_a_phone(base, text)
    if why:
        return "", why
    matches = whole_matches(base, text)
    if not matches:
        return "", "номер модели — кусок длинного числа из письма — отброшен"
    extended = None
    for match in matches:
        value = contact_number(match)
        if value == phone:
            return phone, None
        if value and phone == base and extended is None:
            extended = value
    if extended is not None:
        return extended, None
    return "", "номер указан как факс или добавочный не подтверждён письмом — отброшен"


def _not_a_phone(phone: str, text: str) -> str | None:
    """Проверяем форму, длину и дословное присутствие основного номера в письме."""
    if not _PHONE.fullmatch(phone) or _digit_count(phone) not in PHONE_DIGITS:
        return "номер модели — не телефон (цифры, «+» и разделители, 7–15 цифр) — отброшен"
    if phone not in text:
        return "номер модели в письме не найден — отброшен"
    return None


def whole_matches(phone: str, text: str) -> list[re.Match[str]]:
    """У целого номера не потеряны начальный плюс, код города или последние цифры."""
    pattern = rf"(?<![\d+]){re.escape(phone)}"
    return [match for match in re.finditer(pattern, text) if _whole_number(match)]


def _whole_number(match: re.Match[str]) -> bool:
    """Скобки, пробелы и тире вместе могут разделять части одного номера."""
    text = match.string
    if not match.group().startswith("+") and _NUMBER_BEFORE.search(text, 0, match.start()):
        return False
    end = match.end()
    if _NUMBER_AFTER.match(text, end) and not _NEXT_PHRASE.match(text, end):
        return False
    return _slash_boundary(match)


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
