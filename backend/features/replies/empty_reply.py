"""Пустой ответ рекламодателя: ни своего текста, ни вложений (10.12.2026).

Ответ, где человек ничего не написал — одна цитата нашего письма, подпись после «-- », приписка
телефона, — модель вида ответа читала целиком (`written_by_hand` без своего текста берёт письмо
целиком) и отдавала человеку как непонятный. Узнаём его до модели: под ответом строка `LINE`, а что
дальше — переспрос или человек, — решает проход вида ответа (`reply_kind_pass.py`).

**Пустой — только наверняка.** Пропустить пустой ответ не страшно: его прочтёт модель, как прежде.
Назвать пустым ответ со словами нельзя: по нему уйдёт письмо «ваш ответ пришёл пустым». Поэтому
ответ пустой, только когда сходится всё сразу:

1. вложений нет — ни одной строки файла, даже не сохранённого;
2. своего текста нет: `own_text` без мобильной приписки — пусто, невидимые знаки не в счёт. Подпись
   после «-- » `own_text` отрезает сам;
3. каждая непустая строка письма — не человека: цитата, шапка, приписка, подпись
   (`quoting.mail_lines`) — или из нашего письма: Outlook цитирует его без «>», и слова человека
   между строк цитаты `own_text` не видит;
4. тема — наша: без «Re:», «AW:», «Fwd:» и им подобных она та же, что у одного из наших писем
   переписки. Свои слова в теме — уже ответ.

Подпись без «-- », похожая на подпись, — текст: такой ответ уйдёт модели, как прежде.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from sqlalchemy import ColumnElement, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.features.core.domain import Stage
from backend.features.core.models.attachment import ReplyAttachmentModel
from backend.features.core.models.outreach import MessageModel, ReplyModel
from backend.features.replies.html_text import readable
from backend.features.replies.quoting import mail_lines, own_text, without_footer

#: Строка под пустым ответом — в снимке прохода и на экране.
LINE = "Письмо пришло без текста и вложений"

#: Приставка ответа или пересылки в начале темы на языках почт — «Re:», «AW:», «WG:», «SV:», «Odp:»,
#: «RV:», «Ynt:», — с номером или без («Re[2]:», «RE (3):»).
_PREFIX = re.compile(
    r"^\s*(?:re|fwd?|aw|wg|sv|vs|vb|vl|antw|odp|pd|r|tr|rv|rif|res|enc|ynt|ilt|отв|пер)"
    r"\s*(?:\[\d+\]|\(\d+\))?\s*[:：]\s*",
    re.IGNORECASE,
)
#: Невидимые знаки — категории Юникода: управляющие, форматные (нулевой ширины), пробелы.
_INVISIBLE = frozenset({"Cc", "Cf", "Zs", "Zl", "Zp"})
#: Типографские кавычки и тире, которые почта ставит вместо наших прямых.
_PLAIN = str.maketrans(
    {"\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"', "\u2013": "-", "\u2014": "-"}
)
#: Короче этого кусок без меток должен совпасть со строкой нашего письма целиком: «Yes» есть и в
#: чужом тексте. Длиннее — может быть и частью нашего письма: почта переносит его строки по-своему.
_PIECE = 20


@dataclass(frozen=True, slots=True)
class Ours:
    """Наши письма переписки — что из них может стоять в ответе: темы и тексты."""

    subjects: tuple[str, ...] = ()
    bodies: tuple[str, ...] = ()


def _visible(text: str) -> str:
    """Текст без невидимых знаков: пробелов любых видов, переносов, знаков нулевой ширины."""
    return "".join(c for c in text if not c.isspace() and unicodedata.category(c) not in _INVISIBLE)


def _plain(line: str) -> str:
    """Строка для сравнения с нашим письмом: без меток «>», знаков нулевой ширины, лишних
    пробелов и регистра."""
    kept = "".join(
        c
        for c in line.translate(_PLAIN)
        if c.isspace() or unicodedata.category(c) not in _INVISIBLE
    )
    return " ".join(kept.split()).lstrip("> ").casefold()


def _topic(subject: str | None) -> str:
    """Тема без приставок ответа и пересылки, сколько бы их ни было."""
    text = " ".join((subject or "").translate(_PLAIN).split())
    while (cut := _PREFIX.sub("", text, count=1)) != text:
        text = cut
    return text.casefold()


@dataclass(frozen=True, slots=True)
class _OurText:
    """Наши письма для сравнения: строки целиком и каждое письмо одной строкой."""

    lines: frozenset[str]
    letters: tuple[str, ...]

    @classmethod
    def of(cls, bodies: Iterable[str]) -> _OurText:
        letters = [[_plain(line) for line in body.split("\n")] for body in bodies]
        return cls(
            lines=frozenset(line for letter in letters for line in letter if line),
            letters=tuple(" ".join(line for line in letter if line) for letter in letters),
        )

    def has(self, piece: str) -> bool:
        """Кусок подряд идущих строк ответа — из нашего письма."""
        if piece in self.lines:
            return True
        return len(piece) >= _PIECE and any(piece in letter for letter in self.letters)


def _ours_only(text: str, bodies: Iterable[str]) -> bool:
    """Каждая непустая строка — не человека (`mail_lines`) или из нашего письма: строки без меток
    подряд, до пустой или чужой строки, — кусок одного из наших писем."""
    marked = mail_lines(text)
    ours = _OurText.of(bodies)
    piece: list[str] = []
    for number, line in enumerate([*text.split("\n"), ""]):
        plain = "" if number in marked else _plain(line)
        if plain:
            piece.append(plain)
            continue
        if piece and not ours.has(" ".join(piece)):
            return False
        piece = []
    return True


def is_empty(body: str, *, subject: str | None, attachments: int, ours: Ours) -> bool:
    """Пуст ли ответ: без вложений (`attachments` — сколько строк файлов), без своего текста, все
    строки — не человека или наши, тема — наша (`ours`). Правила — в описании модуля."""
    if attachments:
        return False
    text = readable(body or "")
    if _visible(without_footer(own_text(text))):
        return False
    if not _ours_only(text, ours.bodies):
        return False
    topic = _topic(subject)
    return not topic or topic in {_topic(theirs) for theirs in ours.subjects}


async def found(session: AsyncSession, reply: ReplyModel) -> bool:
    """Пуст ли ответ `reply` (`is_empty`): вложения, наши письма переписки и их темы — из базы."""
    files = await session.scalar(
        select(func.count())
        .select_from(ReplyAttachmentModel)
        .where(ReplyAttachmentModel.reply_id == reply.id)
    )
    ours = Ours()
    if reply.thread_id is not None:
        letters = select(MessageModel.subject, MessageModel.body).where(
            MessageModel.thread_id == reply.thread_id
        )
        rows = (await session.execute(letters)).all()
        ours = Ours(
            subjects=tuple(subject or "" for subject, _ in rows),
            bodies=tuple(body or "" for _, body in rows),
        )
    return is_empty(reply.raw_body, subject=reply.subject, attachments=files or 0, ours=ours)


def marked(snapshot: Mapping[str, Any] | None) -> bool:
    """Снимок прохода вида ответа называет ответ пустым (`reply_kind_pass`)."""
    return (
        snapshot is not None
        and snapshot.get("stage") == Stage.ADVERTISERS.value
        and snapshot.get("empty") is True
    )


def marked_column() -> ColumnElement[bool]:
    """`marked` запросом. Снимка нет — не пустой: без `coalesce` сравнение с NULL было бы не «нет»,
    а «неизвестно», и такой ответ выпал бы из выборки вместе с пустыми."""
    snapshot = {"stage": Stage.ADVERTISERS.value, "empty": True}
    return func.coalesce(ReplyModel.model_parse.contains(snapshot), False).is_(True)
