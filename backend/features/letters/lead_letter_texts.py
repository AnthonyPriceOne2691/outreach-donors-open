"""Тексты писем лиду рекламодателя без человека: уточнение, напоминание по таймеру и переспрос.

Все письма — без модели, неизменяемым текстом, как добивки (`template.FOLLOWUP`): переписывать в
них нечего, а уходят они в начатый разговор, где первое письмо процитировано целиком. Файлы — рядом
с остальными шаблонами (`templates/advertiser_clarify.txt`, `advertiser_reminder.txt`,
`advertiser_empty_ask.txt`) и проходят ревью кодом; разбор и проверки — те же (`template.load`):
набор зон, подпись с именем и почтовым адресом отправителя. Свой модуль, а не строки в
`template.py`: тот у своего потолка длины.

**Тексты утверждены 02.12.2026, переспрос — 09.12.2026** (`APPROVED`). Флаг — ворота: пока текст
письма не утверждён, лид его вида не паркуется — ждёт человека, как ждал (`replies/lead_park.py`);
проверяет это тот, кто паркует, до строки `lead_letters`, а не отправка у готового письма. Правка
текста — снова на согласование: флаг закрывается тем же ревью.

**Письма английские** (`english`, 10.12.2026). Свой текст первого письма рассылка может завести и
на другом языке; переспрос пустого ответа по-английски в такой переписке не уходит.
"""

from __future__ import annotations

import re

from backend.features.letters.template import (
    HEADER_RE,
    PLACEHOLDER_RE,
    TEMPLATES,
    Spec,
    Template,
    ZoneKind,
    load,
)

#: Утверждён ли текст письма: `clarify` — уточнение предложения, `reminder` — напоминание по
#: таймеру, `empty-ask` — переспрос пустого ответа. `False` — текст не утверждён: лид с таким видом
#: ответа не паркуется. Открывается правкой этой строки вместе с утверждённым текстом — одним ревью.
APPROVED: dict[str, bool] = {"clarify": True, "reminder": True, "empty-ask": True}

CLARIFY_PATH = TEMPLATES / "advertiser_clarify.txt"
REMINDER_PATH = TEMPLATES / "advertiser_reminder.txt"
EMPTY_ASK_PATH = TEMPLATES / "advertiser_empty_ask.txt"

#: Уточнение: приветствие, «первое письмо было неясным», как устроено предложение, просьба
#: с условиями, подпись. Все зоны неизменяемые — модель сюда не зовут.
CLARIFY = Spec(
    zones=dict.fromkeys(("greeting", "clarify", "offer", "ask", "signature"), ZoneKind.FIXED),
    corridor=False,
)

#: Напоминание: приветствие, «проверяю, как дела», просьба, подпись — как у добивки, и тоже
#: целиком неизменяемое.
REMINDER = Spec(
    zones=dict.fromkeys(("greeting", "reminder", "ask", "signature"), ZoneKind.FIXED),
    corridor=False,
)

#: Переспрос пустого ответа: приветствие, «ответ пришёл пустым», просьба прислать ещё раз, подпись.
EMPTY_ASK = Spec(
    zones=dict.fromkeys(("greeting", "empty", "ask", "signature"), ZoneKind.FIXED),
    corridor=False,
)

#: Частые английские слова: в английском тексте первого письма их несколько, в немецком,
#: испанском или польском — редко больше одного.
_ENGLISH_WORDS = frozenset(
    {"the", "and", "you", "your", "with", "for", "this", "that", "are", "our", "would", "about"}
)
_WORD = re.compile(r"[^\W\d_]+")
#: Доля латиницы без диакритики среди букв, с которой текст считается английским.
_LATIN_SHARE = 0.95
#: Сколько разных частых английских слов нужно найти.
_ENGLISH_HITS = 3


def clarify() -> Template:
    """Текст уточнения предложения — файлом, а не у рассылки: письмо одно на всех лидов."""
    return load(CLARIFY_PATH, CLARIFY)


def reminder() -> Template:
    """Текст напоминания по таймеру — файлом, как и уточнение."""
    return load(REMINDER_PATH, REMINDER)


def empty_ask() -> Template:
    """Текст переспроса пустого ответа — файлом, как и уточнение."""
    return load(EMPTY_ASK_PATH, EMPTY_ASK)


def english(stored: str | None) -> bool:
    """Английское ли первое письмо рассылки (`campaigns.letter_template`): своего текста нет —
    умолчание этапа, оно английское. Свой — без пояснений, заголовков зон и подстановок: буквы
    почти все латиница без диакритики и есть хотя бы три частых английских слова. Сомнение —
    «нет»: английский переспрос на чужом языке разговора хуже, чем ответ, ждущий человека."""
    if not stored or not stored.strip():
        return True
    kept = (
        line
        for line in stored.splitlines()
        if not line.startswith("#") and HEADER_RE.match(line) is None
    )
    text = PLACEHOLDER_RE.sub(" ", "\n".join(kept))
    letters = [char for char in text if char.isalpha()]
    if not letters:
        return False
    latin = sum(1 for char in letters if char.isascii())
    words = {word.casefold() for word in _WORD.findall(text)}
    return latin / len(letters) >= _LATIN_SHARE and len(words & _ENGLISH_WORDS) >= _ENGLISH_HITS
