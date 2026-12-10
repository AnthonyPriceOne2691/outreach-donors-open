"""Карточки файлов переписки: к нашему письму, ждущий ответа и правила загрузки.

Своим модулем с 10.12.2026: `schemas.py` у потолка длины. Имена — и оттуда, как до переезда.
"""

from __future__ import annotations

from pydantic import BaseModel

from backend.features.core.models.outgoing_attachment import OutgoingAttachmentModel
from backend.features.letters import outgoing_files


class LetterFileCard(BaseModel):
    """Файл к нашему письму: сведения без тела. У письма (`LetterCard.attachments`)
    сам файл — отдельным запросом (`GET /api/messages/{message_id}/attachments/{id}`),
    только на скачивание; ждущий ответа (`ThreadView.pending_files`) — тот, что
    приложили к переписке и ещё ни с одним письмом не отправили."""

    id: int
    name: str
    #: Байт.
    size: int

    @classmethod
    def of(cls, row: OutgoingAttachmentModel) -> LetterFileCard:
        return cls(id=row.id, name=row.name, size=row.size)


class FileRulesCard(BaseModel):
    """Правила файла к ответу — те же числа, что проверяет сервер
    (`letters/outgoing_files.py`). Экран проверяет по ним файл до загрузки — файл
    больше тела запроса отбил бы nginx страницей без слов — и задаёт `accept`
    у кнопки, не держа второй копии чисел."""

    #: Байт на файл.
    max_file_bytes: int
    #: Байт на все файлы одного письма вместе.
    max_letter_bytes: int
    max_files: int
    #: Расширения без точки, в нижнем регистре.
    extensions: list[str]
    #: Сколько дней приложенный файл ждёт письма — потом убирается сам.
    pending_days: int

    @classmethod
    def current(cls) -> FileRulesCard:
        return cls(
            max_file_bytes=outgoing_files.MAX_FILE_BYTES,
            max_letter_bytes=outgoing_files.MAX_LETTER_BYTES,
            max_files=outgoing_files.MAX_FILES,
            extensions=list(outgoing_files.EXTENSIONS),
            pending_days=outgoing_files.PENDING_DAYS,
        )


class OutgoingFileCard(BaseModel):
    """Файл, приложенный к будущему ответу: номер идёт в `file_ids` ответа."""

    id: int
    name: str
    #: Байт.
    size: int
    #: Тип из нашего белого списка — не тот, что назвал браузер.
    content_type: str

    @classmethod
    def of(cls, row: OutgoingAttachmentModel) -> OutgoingFileCard:
        return cls(id=row.id, name=row.name, size=row.size, content_type=row.content_type)
