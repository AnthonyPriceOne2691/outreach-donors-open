"""Полный список доменов рассылки для проверки их состояния.

У ящиков может не быть общей строки лимита, а у заведённого домена ещё может не быть
ящиков. Поэтому читаем оба источника независимо, включая паузы и все этапы рассылки.
Ключ сохраняет каждую метку имени, в том числе www и почтовые поддомены.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.features.core.models.outreach import SenderModel, SendingDomainModel
from backend.shared.net.idn import ascii_host


def normalize(domain: str | None) -> str:
    """Полное имя в единой форме для списка и сравнения. Пустому значению ключа нет."""
    name = (domain or "").strip().lower().rstrip(".")
    return ascii_host(name) if name else ""


def matches(left: str | None, right: str | None) -> bool:
    """Совпадают только два непустых полных имени после нормализации."""
    key = normalize(left)
    return bool(key) and key == normalize(right)


async def collect(session: AsyncSession) -> list[str]:
    """Прочитать оба источника одним запросом и вернуть отсортированные уникальные имена.

    Разные записи одного IDN объединяются после перевода в ASCII. Транзакцией управляет
    вызывающий код. Для сбора достаточно столбцов domain, обращения к DNS не нужны.
    """
    query = select(SenderModel.domain).union_all(select(SendingDomainModel.domain))
    rows = await session.scalars(query)
    return sorted({key for raw in rows if (key := normalize(raw))})
