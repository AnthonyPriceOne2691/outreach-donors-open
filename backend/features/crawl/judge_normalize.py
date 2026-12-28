"""Восстановление отсутствующего verdict во временной копии строк судьи.

Копию создаёт вызывающий в своей сессии PostgreSQL. Обращение по имени схемы
pg_temp исключает запись в постоянную таблицу. Факты старой формы читаются
с пустым verdict. Значение ответа модели по совету не восстанавливается.
"""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from backend.features.crawl.judge_facts import CODE_FLAGS, SECOND_KEYS, VERDICTS, LinkFacts


class AmbiguousFactsError(ValueError):
    """Копия содержит данные, которые нельзя однозначно исправить."""


def _validate(body: object) -> None:
    if not isinstance(body, dict) or not all(isinstance(key, str) for key in body):
        raise AmbiguousFactsError("Факты строки суда должны быть объектом JSON")
    if body.get("verdict", "") not in ("", *VERDICTS):
        raise AmbiguousFactsError("Неизвестный ответ судьи")
    if any(not isinstance(body[key], bool) for key in CODE_FLAGS if key in body):
        raise AmbiguousFactsError("Неверный тип признака кода")
    second = set(SECOND_KEYS).intersection(body)
    if second and (second != set(SECOND_KEYS) or any(not isinstance(body[k], str) for k in second)):
        raise AmbiguousFactsError("Неполные или неверные поля второго круга")
    if body.get("second_advice", "") not in ("", *VERDICTS):
        raise AmbiguousFactsError("Неизвестный совет второго круга")
    if LinkFacts.from_json(body) is None:
        raise AmbiguousFactsError("Неверная форма сохранённых фактов судьи")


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
            if not isinstance(number, int) or number in seen:
                raise AmbiguousFactsError("Неоднозначный номер строки суда")
            seen.add(number)
            _validate(body)
            if "verdict" not in body:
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
        if set(changed) != missing:
            raise AmbiguousFactsError("Состав временной копии изменился при записи")
        return len(missing)
