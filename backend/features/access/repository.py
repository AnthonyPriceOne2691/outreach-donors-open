"""Учётки и журнал: чтение, заведение, правка.

Правило, ради которого этот модуль существует отдельно: **запись
в журнал идёт в той же транзакции, что и само действие**. Журнал,
который пишется отдельно, врёт именно тогда, когда нужен: при сбое
на середине остаётся либо действие без следа, либо след без действия.
Поэтому здесь нет ни одного коммита — транзакцией управляет вызывающий.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import insert, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from backend.features.access.passwords import hash_password
from backend.features.access.permissions import Actor, has_permission
from backend.features.core.domain import AuditAction, Permission, Stage, UserRole
from backend.features.core.models.access import AuditLogModel, UserModel

#: Этап действия в подробностях записи журнала — ключ и значение кодом этапа (`Stage`):
#: «этап: sales». По нему журнал прячет действия продаж от учётки без права «Продажи»
#: (`access/journal.py`, П2); экран называет значение словами.
STAGE_KEY = "этап"


class EmailTakenError(ValueError):
    """Учётка с такой почтой уже есть. Заводить вторую нельзя: один
    человек в журнале должен быть одной строкой."""


def normalize_email(email: str) -> str:
    """Почта хранится в нижнем регистре и без краевых пробелов.

    Иначе `Ivan@site-sample.com` и `ivan@site-sample.com` заводятся как двое, а в журнале
    это два разных человека, хотя человек один.
    """
    return (email or "").strip().lower()


def actor_of(user: UserModel) -> Actor:
    """Модель базы → то, с чем работает проверка прав."""
    return Actor(
        user_id=user.id,
        role=user.role,
        is_active=user.is_active,
        overrides=user.permissions,
    )


class AccessRepository:
    """Доступ к учёткам и журналу."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    # --- чтение ---

    async def by_email(self, email: str) -> UserModel | None:
        rows = await self._session.execute(
            select(UserModel).where(UserModel.email == normalize_email(email))
        )
        return rows.scalar_one_or_none()

    async def by_id(self, user_id: int) -> UserModel | None:
        return await self._session.get(UserModel, user_id)

    async def all_users(self) -> Sequence[UserModel]:
        rows = await self._session.execute(select(UserModel).order_by(UserModel.email))
        return rows.scalars().all()

    async def count(self) -> int:
        rows = await self._session.execute(select(UserModel.id))
        return len(rows.scalars().all())

    async def count_active_admins(self) -> int:
        """Сколько людей сейчас могут завести учётку и выдать права.

        Число нужно ровно в одном месте — перед тем как отобрать у админа
        роль, учётку или право `users`. Ноль здесь означает сервис, в который
        никто не может впустить нового человека.

        Считается по действию `users`, а не по роли (аудит 10.10.2026): админ
        с `{"users": false}` в раздел учёток не войдёт, а оператор с
        `{"users": true}` войдёт. Судит та же проверка, что пускает в раздел
        (`has_permission`), — своя копия матрицы в запросе однажды разошлась бы
        с ней. Учёток единицы, и прочитать их все дешевле, чем держать копию.
        """
        rows = await self._session.execute(select(UserModel).where(UserModel.is_active.is_(True)))
        return sum(
            1 for user in rows.scalars().all() if has_permission(actor_of(user), Permission.USERS)
        )

    # --- изменение ---

    async def create(
        self,
        *,
        email: str,
        password: str,
        role: UserRole,
        author_id: int | None = None,
    ) -> UserModel:
        """Завести учётку. Пароль приходит уже сгенерированным: показать
        его один раз — забота вызывающего, хранить его негде.

        bcrypt — в пуле потоков, как у входа (`login.py`): четверть секунды счёта в цикле
        событий держала бы все запросы сервиса, а не только этот (аудит 19.11.2026).
        С минуты заведения идёт срок разового пароля (`passwords.one_time_expired`)."""
        user = UserModel(
            email=normalize_email(email),
            password_hash=await asyncio.to_thread(hash_password, password),
            role=role,
            is_active=True,
            must_change_password=True,
            password_set_at=datetime.now(UTC),
        )
        # Вставка идёт во вложенной транзакции: отказ уникальности иначе
        # отравляет всю сессию, и вызывающий не может ни продолжить работу,
        # ни даже аккуратно закрыться. С точкой сохранения откатывается
        # только неудачная вставка.
        try:
            async with self._session.begin_nested():
                self._session.add(user)
                await self._session.flush()
        except IntegrityError as exc:
            raise EmailTakenError(f"Учётка {normalize_email(email)} уже существует") from exc

        await self.record(
            AuditAction.USER_CREATED,
            author_id=author_id,
            target=f"user:{user.id}",
            details={"email": user.email, "role": role.value},
        )
        return user

    async def set_password(
        self,
        user_id: int,
        password: str,
        *,
        one_time: bool,
        author_id: int | None = None,
    ) -> str:
        """Сменить пароль. `one_time` — пароль выдан админом, и человек
        обязан сменить его при первом входе.

        Автор по умолчанию — сам владелец учётки. При сбросе админом автор
        другой, и это обязано быть видно: «сотрудник сменил себе пароль»
        и «админ выдал сотруднику новый» — разные события, и второе
        интересно ровно тогда, когда разбираются с доступом.

        Возвращает хеш, который лёг в базу: новый хеш закрывает пропуска, выданные
        до смены, и пропуск после смены выдаётся по нему (`tokens.password_stamp`).

        Хеш — в пуле потоков, как при заведении (`create`).

        С минуты смены идёт срок разового пароля, а счёт неудач и пауза входа снимаются
        (аудит 20.11.2026): неудачи подбирали прежний пароль, и человек с новым разовым от
        админа входит сразу, а не после паузы.
        """
        password_hash = await asyncio.to_thread(hash_password, password)
        await self._session.execute(
            update(UserModel)
            .where(UserModel.id == user_id)
            .values(
                password_hash=password_hash,
                must_change_password=one_time,
                password_set_at=datetime.now(UTC),
                failed_logins=0,
                locked_until=None,
            )
        )
        await self.record(
            AuditAction.PASSWORD_CHANGED,
            author_id=author_id if author_id is not None else user_id,
            target=f"user:{user_id}",
        )
        return password_hash

    async def update_access(
        self,
        user_id: int,
        *,
        role: UserRole | None = None,
        is_active: bool | None = None,
        permissions: dict[str, Any] | None = None,
        author_id: int | None = None,
    ) -> None:
        """Роль, активность и точечные права. Удаления учётки нет: вместе
        с ней ушла бы история её действий."""
        values: dict[str, Any] = {}
        if role is not None:
            values["role"] = role
        if is_active is not None:
            values["is_active"] = is_active
        if permissions is not None:
            values["permissions"] = permissions
        if not values:
            return

        await self._session.execute(
            update(UserModel).where(UserModel.id == user_id).values(**values)
        )
        await self.record(
            AuditAction.USER_UPDATED,
            author_id=author_id,
            target=f"user:{user_id}",
            details={k: (v.value if isinstance(v, UserRole) else v) for k, v in values.items()},
        )

    async def note_login(self, user_id: int, *, now: datetime | None = None) -> None:
        """Удачный вход: минута входа, запись журнала — и счёт неудач подряд с нуля."""
        await self._session.execute(
            update(UserModel)
            .where(UserModel.id == user_id)
            .values(last_login_at=now or datetime.now(UTC), failed_logins=0, locked_until=None)
        )
        await self.record(AuditAction.LOGIN, author_id=user_id, target=f"user:{user_id}")

    async def count_failure(self, user_id: int) -> int:
        """Ещё одна неудача входа подряд — сколько их теперь. Прибавка одной командой в базе, а
        не чтением и записью: две неудачи разом иначе считались бы за одну (`access/lockout.py`)."""
        rows = await self._session.execute(
            update(UserModel)
            .where(UserModel.id == user_id)
            .values(failed_logins=UserModel.failed_logins + 1)
            .returning(UserModel.failed_logins)
        )
        return int(rows.scalar_one())

    async def pause_login(self, user_id: int, *, until: datetime) -> None:
        """Вход учётки на паузе до `until` (`access/lockout.py`)."""
        await self._session.execute(
            update(UserModel).where(UserModel.id == user_id).values(locked_until=until)
        )

    # --- журнал ---

    async def record(
        self,
        action: AuditAction,
        *,
        author_id: int | None = None,
        target: str | None = None,
        details: dict[str, Any] | None = None,
        stage: Stage | None = None,
    ) -> None:
        """Записать событие. Без коммита: запись обязана попасть в ту же
        транзакцию, что и само действие.

        `stage` — этап, к которому относится действие, — ложится в подробности
        (`STAGE_KEY`) в момент действия, а не узнаётся потом по строке, о которой
        запись: строку удаляют (снятая запись стоп-листа, чистка проб), а журнал
        обязан знать этап и тогда (проверка ветки 12.10.2026). Свой «этап»
        вызывающего — словами — сильнее: он уже говорит то же самое.
        """
        if stage is not None:
            details = {STAGE_KEY: stage.value, **(details or {})}
        self._session.add(
            AuditLogModel(
                user_id=author_id,
                action=action,
                target=target,
                details=details,
            )
        )

    async def record_many(
        self,
        action: AuditAction,
        events: Sequence[tuple[int | None, str | None, dict[str, Any] | None]],
    ) -> None:
        """Много событий одного вида — одной вставкой: (автор, на что, подробности). Загрузка
        доноров списком пишет строку журнала о цене каждому донору (`donors/bulk_entry.py`), их
        до десяти тысяч — объект на событие стоил бы секунды. Без коммита, как `record`."""
        if events:
            await self._session.execute(
                insert(AuditLogModel),
                [
                    {"user_id": author, "action": action, "target": target, "details": details}
                    for author, target, details in events
                ],
            )

    async def journal(self, *, limit: int = 100) -> Sequence[AuditLogModel]:
        rows = await self._session.execute(
            select(AuditLogModel).order_by(AuditLogModel.created_at.desc()).limit(limit)
        )
        return rows.scalars().all()
