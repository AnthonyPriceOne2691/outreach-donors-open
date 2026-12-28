"""Восстановление отсутствующего verdict во временной копии строк судьи.

Копию создаёт вызывающий в своей сессии PostgreSQL. Обращение по имени схемы
pg_temp исключает запись в постоянную таблицу. Факты старой формы читаются
с пустым verdict. Значение ответа модели по совету не восстанавливается.
"""

from __future__ import annotations

from typing import Literal, NamedTuple

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from backend.features.crawl.judge_facts import CODE_FLAGS, SECOND_KEYS, VERDICTS, LinkFacts


class AmbiguousFactsError(ValueError):
    """Копия содержит данные, которые нельзя однозначно исправить."""


class FactCheck(NamedTuple):
    """Состояние записи и безопасная причина отказа без содержимого фактов."""

    status: Literal["valid", "fixable", "ambiguous"]
    reason: str = ""


def classify_facts(body: object) -> FactCheck:
    """Проверить факты без изменения входа. Исправим только пропуск verdict."""
    if not isinstance(body, dict) or not all(isinstance(key, str) for key in body):
        return FactCheck("ambiguous", "Факты строки суда должны быть объектом JSON")
    second = set(SECOND_KEYS).intersection(body)
    if body.get("verdict", "") not in ("", *VERDICTS):
        reason = "Неизвестный ответ судьи"
    elif any(not isinstance(body[key], bool) for key in CODE_FLAGS if key in body):
        reason = "Неверный тип признака кода"
    elif second and (
        second != set(SECOND_KEYS) or any(not isinstance(body[k], str) for k in second)
    ):
        reason = "Неполные или неверные поля второго круга"
    elif body.get("second_advice", "") not in ("", *VERDICTS):
        reason = "Неизвестный совет второго круга"
    elif LinkFacts.from_json(body) is None:
        reason = "Неверная форма сохранённых фактов судьи"
    else:
        return FactCheck("valid" if "verdict" in body else "fixable")
    return FactCheck("ambiguous", reason)


async def normalize_copy(session: AsyncSession) -> int:
    """Проверить всю временную копию и добавить только пропущенный ключ.

    Границей внешней транзакции управляет вызывающий. При ошибке сверки
    откатывается весь набор изменений внутри точки сохранения.
    """
    async with session.begin_nested():
        rows = await session.execute(
            text("SELECT id, facts FROM pg_temp.judge_copy ORDER BY id FOR UPDATE")
        )
        seen: set[int] = set()
        missing: set[int] = set()
        for number, body in rows:
            if not isinstance(number, int) or isinstance(number, bool) or number in seen:
                raise AmbiguousFactsError("Неоднозначный номер строки суда")
            seen.add(number)
            check = classify_facts(body)
            if check.status == "ambiguous":
                raise AmbiguousFactsError(check.reason)
            if check.status == "fixable":
                missing.add(number)
        if not missing:
            return 0
        changed = await session.scalars(
            text(
                "UPDATE pg_temp.judge_copy "
                "SET facts = facts || jsonb_build_object('verdict', '') "
                "WHERE NOT (facts ? 'verdict') RETURNING id"
            )
        )
        returned = list(changed)
        if (
            len(returned) != len(missing)
            or any(not isinstance(value, int) or isinstance(value, bool) for value in returned)
            or set(returned) != missing
        ):
            raise AmbiguousFactsError("Состав временной копии изменился при записи")
        return len(missing)
