"""Правила доступа без сервера: счётчик попыток и управление учётками.

Сюда вынесено то, что должно проверяться без HTTP: правило, которое
живёт только в обработчике запроса, из быстрых тестов исчезает.
Время в счётчике попыток подаётся снаружи — тест на подборе пароля,
который ждёт минуту, не запускают.
"""

from __future__ import annotations

import threading
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from backend.features.access.administration import (
    LastAdminError,
    NotConfirmedError,
    SelfLockoutError,
    UnknownUserError,
    change_own_password,
    confirm_own_password,
    create_user,
    reset_password,
    update_access,
)
from backend.features.access.attempts import LoginAttempts, TooManyAttemptsError
from backend.features.access.passwords import hash_password, verify_password
from backend.features.access.permissions import has_permission
from backend.features.access.repository import AccessRepository, actor_of
from backend.features.access.tokens import password_changed_since, read_token
from backend.features.core.domain import Permission, UserRole
from backend.features.core.models.access import UserModel
from backend.shared.sliding_window import MINUTE, SlidingWindow
from sqlalchemy.ext.asyncio import AsyncSession

MakeUser = Callable[..., Awaitable[UserModel]]
NOW = datetime(2026, 9, 19, 12, 0, tzinfo=UTC)


class TestLoginAttempts:
    def test_limit_is_reached_and_then_refuses(self) -> None:
        counter = LoginAttempts(limit=3)
        for _ in range(3):
            counter.failed("email:ivan@site-sample.com", now=NOW)

        with pytest.raises(TooManyAttemptsError, match="Повторите через"):
            counter.check("email:ivan@site-sample.com", now=NOW)

    def test_window_moves(self) -> None:
        """Окно скользящее: минуту спустя старые попытки не считаются."""
        counter = LoginAttempts(limit=3)
        for _ in range(3):
            counter.failed("email:ivan@site-sample.com", now=NOW)

        counter.check("email:ivan@site-sample.com", now=NOW + timedelta(minutes=1, seconds=1))

    def test_keys_do_not_mix(self) -> None:
        counter = LoginAttempts(limit=2)
        counter.failed("email:ivan@site-sample.com", "addr:1.2.3.4", now=NOW)
        counter.failed("email:ivan@site-sample.com", "addr:1.2.3.4", now=NOW)

        # Перебор по чужой почте с того же адреса ловится адресом,
        # хотя у этой почты попыток ещё не было.
        with pytest.raises(TooManyAttemptsError):
            counter.check("email:другой@site-sample.com", "addr:1.2.3.4", now=NOW)

    def test_success_clears_the_count(self) -> None:
        counter = LoginAttempts(limit=2)
        counter.failed("email:ivan@site-sample.com", now=NOW)
        counter.succeeded("email:ivan@site-sample.com")
        counter.failed("email:ivan@site-sample.com", now=NOW)

        counter.check("email:ivan@site-sample.com", now=NOW)

    def test_old_records_do_not_pile_up(self) -> None:
        """Счётчик живёт столько же, сколько процесс: без уборки словарь
        растёт на каждую новую почту и не уменьшается никогда."""
        counter = LoginAttempts(limit=5)
        for i in range(100):
            counter.failed(f"email:{i}@site-sample.com", now=NOW)

        later = NOW + timedelta(minutes=2)
        for i in range(100):
            counter.check(f"email:{i}@site-sample.com", now=later)

        assert counter.tracked == 0

    def test_one_off_keys_do_not_stay_in_memory(self) -> None:
        """Разовый адрес второй раз не спросят: `fresh` до него не дойдёт, и его
        выметает запись следующего. Иначе адрес лежал бы до перезапуска процесса."""
        window = SlidingWindow()
        for number in range(100):
            window.record(f"one-off-{number}", now=NOW)

        window.record("next", now=NOW + 2 * MINUTE)

        assert window.tracked == 1

    def test_sweep_keeps_what_is_still_in_the_window(self) -> None:
        window = SlidingWindow()
        window.record("old", now=NOW)
        window.record("recent", now=NOW + MINUTE / 2)

        window.record("next", now=NOW + MINUTE)

        assert window.tracked == 2
        assert window.count("recent", now=NOW + MINUTE) == 1


class TestAdministration:
    async def test_created_user_gets_a_password_that_works(self, session: AsyncSession) -> None:
        admin = await _admin(session)

        user, password = await create_user(
            session, email="новичок@site-sample.com", role=UserRole.OPERATOR, author=actor_of(admin)
        )

        assert verify_password(password, user.password_hash)
        assert user.must_change_password is True

    async def test_one_time_passwords_differ(self, session: AsyncSession) -> None:
        admin = await _admin(session)
        _, first = await create_user(
            session, email="первый@site-sample.com", role=UserRole.OPERATOR, author=actor_of(admin)
        )
        _, second = await create_user(
            session, email="второй@site-sample.com", role=UserRole.OPERATOR, author=actor_of(admin)
        )
        assert first != second

    async def test_own_password_is_not_reset_but_changed(self, session: AsyncSession) -> None:
        """Сброс себе — разовый пароль без старого: обход правила «свой пароль меняется
        только со старым». С 10.10.2026 он ещё и закрыл бы свой сеанс (сброс закрывает
        выданные пропуска) раньше, чем окно покажет разовый."""
        admin = await _admin(session)
        before = admin.password_hash

        with pytest.raises(SelfLockoutError, match="меняют со старым"):
            await reset_password(session, user_id=admin.id, author=actor_of(admin))

        await session.refresh(admin)
        assert admin.password_hash == before

    async def test_reset_requires_a_known_user(self, session: AsyncSession) -> None:
        admin = await _admin(session)
        with pytest.raises(UnknownUserError, match="9999"):
            await reset_password(session, user_id=9999, author=actor_of(admin))

    async def test_disabled_admin_does_not_count_as_a_spare(
        self, session: AsyncSession, make_user: MakeUser
    ) -> None:
        """Отключённый админ выглядит как запасной, но войти не может —
        и если считать его, сервис останется без единого действующего."""
        admin = await _admin(session)
        second = await make_user("запасной@site-sample.com", role=UserRole.ADMIN)
        await update_access(session, user_id=second.id, author=actor_of(admin), is_active=False)

        with pytest.raises(LastAdminError):
            await update_access(
                session, user_id=admin.id, author=actor_of(second), role=UserRole.OPERATOR
            )

    async def test_demoting_an_operator_is_never_blocked(
        self, session: AsyncSession, make_user: MakeUser
    ) -> None:
        admin = await _admin(session)
        operator = await make_user("оператор@site-sample.com", role=UserRole.OPERATOR)

        await update_access(session, user_id=operator.id, author=actor_of(admin), is_active=False)

        await session.refresh(operator)
        assert operator.is_active is False

    async def test_self_lockout_names_the_reason(
        self, session: AsyncSession, make_user: MakeUser
    ) -> None:
        admin = await _admin(session)
        await make_user("второй@site-sample.com", role=UserRole.ADMIN)

        with pytest.raises(SelfLockoutError, match="самого себя"):
            await update_access(
                session, user_id=admin.id, author=actor_of(admin), role=UserRole.OPERATOR
            )

    async def test_sole_admin_cannot_take_his_own_users_right(self, session: AsyncSession) -> None:
        """Аудит 10.10.2026: `{"users": false}` на себе проходил мимо проверки роли —
        и раздел учёток закрывался для всех, вернуть его могла только команда на сервере."""
        admin = await _admin(session)

        with pytest.raises(SelfLockoutError, match="самого себя"):
            await update_access(
                session, user_id=admin.id, author=actor_of(admin), permissions={"users": False}
            )

        await session.refresh(admin)
        assert has_permission(actor_of(admin), Permission.USERS)

    async def test_users_right_is_taken_while_another_admin_keeps_it(
        self, session: AsyncSession, make_user: MakeUser
    ) -> None:
        """Отобрать право у другого админа можно: управлять учётками остаётся кому."""
        admin = await _admin(session)
        second = await make_user("второй@site-sample.com", role=UserRole.ADMIN)

        await update_access(
            session, user_id=second.id, author=actor_of(admin), permissions={"users": False}
        )

        await session.refresh(second)
        assert not has_permission(actor_of(second), Permission.USERS)

    @pytest.mark.parametrize(
        "change",
        [
            {"role": UserRole.OPERATOR},
            {"is_active": False},
            {"permissions": {"users": False}},
        ],
        ids=["demote", "disable", "override"],
    )
    async def test_admin_without_the_users_right_is_not_a_spare(
        self, session: AsyncSession, make_user: MakeUser, change: dict[str, Any]
    ) -> None:
        """Второй админ по роли, но с `{"users": false}`: в раздел учёток он не войдёт.
        Счёт по роли видел двоих и пропускал — раздел запирался (аудит 10.10.2026)."""
        admin = await _admin(session)
        hollow = await make_user(
            "без-права@site-sample.com", role=UserRole.ADMIN, permissions={"users": False}
        )

        with pytest.raises(LastAdminError, match="заводить учётки"):
            await update_access(session, user_id=admin.id, author=actor_of(hollow), **change)

        await session.refresh(admin)
        assert has_permission(actor_of(admin), Permission.USERS)

    async def test_operator_with_the_users_right_is_a_spare(
        self, session: AsyncSession, make_user: MakeUser
    ) -> None:
        """И в обратную сторону: оператору с `{"users": true}` раздел открыт — он
        запасной, и разжаловать единственного админа по роли при нём можно."""
        admin = await _admin(session)
        keeper = await make_user("хранитель@site-sample.com", permissions={"users": True})

        await update_access(
            session, user_id=admin.id, author=actor_of(keeper), role=UserRole.OPERATOR
        )

        await session.refresh(admin)
        assert admin.role is UserRole.OPERATOR

    async def test_own_password_change_clears_the_one_time_flag(
        self, session: AsyncSession, make_user: MakeUser, jwt_secret: None
    ) -> None:
        user = await make_user("ivan@site-sample.com", must_change_password=True)
        before = user.password_hash

        token = await change_own_password(
            session,
            user_id=user.id,
            current="пароль-для-теста",
            new="три слова подряд длиннее",
        )

        await session.refresh(user)
        assert user.must_change_password is False
        assert verify_password("три слова подряд длиннее", user.password_hash)
        # Новый пропуск — по новому паролю: прежние смена закрыла, этот действует.
        issued = read_token(token)
        assert issued.user_id == user.id
        assert not password_changed_since(issued, user.password_hash)
        assert password_changed_since(issued, before)


class TestBcryptOffTheLoop:
    """bcrypt считается в пуле потоков, а не в цикле событий (аудит 19.11.2026): четверть
    секунды счёта в цикле держала бы все запросы сервиса, процесс у него один. У входа так
    давно (`login.py`); заведение, сброс и смена своего пароля считали в цикле — смена трижды
    за запрос, и удачная смена обнуляет счётчик попыток."""

    @pytest.fixture
    def threads(self, monkeypatch: pytest.MonkeyPatch) -> list[int]:
        """Потоки, в которых считался bcrypt: хеш учётки и сверка при смене своего пароля."""
        seen: list[int] = []

        def hashed(plain: str) -> str:
            seen.append(threading.get_ident())
            return hash_password(plain)

        def checked(plain: str, password_hash: str | None) -> bool:
            seen.append(threading.get_ident())
            return verify_password(plain, password_hash)

        monkeypatch.setattr("backend.features.access.repository.hash_password", hashed)
        monkeypatch.setattr("backend.features.access.administration.verify_password", checked)
        return seen

    async def test_a_new_account_is_hashed_off_the_loop(
        self, session: AsyncSession, threads: list[int]
    ) -> None:
        admin = await _admin(session)
        threads.clear()

        await create_user(
            session,
            email="новичок@team.example.test",
            role=UserRole.OPERATOR,
            author=actor_of(admin),
        )

        assert len(threads) == 1, "хеш разового пароля не считали"
        assert threading.get_ident() not in threads, "bcrypt — в потоке цикла событий"

    async def test_a_reset_is_hashed_off_the_loop(
        self, session: AsyncSession, make_user: MakeUser, threads: list[int]
    ) -> None:
        admin = await _admin(session)
        target = await make_user("сотрудник@team.example.test")
        threads.clear()

        await reset_password(session, user_id=target.id, author=actor_of(admin))

        assert len(threads) == 1, "хеш разового пароля не считали"
        assert threading.get_ident() not in threads, "bcrypt — в потоке цикла событий"

    async def test_own_change_checks_and_hashes_off_the_loop(
        self, session: AsyncSession, make_user: MakeUser, threads: list[int], jwt_secret: None
    ) -> None:
        """Обе сверки — старого и «не тот же ли» — и хеш нового: три счёта на запрос."""
        user = await make_user("сотрудник@team.example.test")
        threads.clear()

        await change_own_password(
            session, user_id=user.id, current="пароль-для-теста", new="три слова подряд длиннее"
        )

        assert len(threads) == 3, "сверка старого, сверка нового со старым, хеш нового"
        assert threading.get_ident() not in threads, "bcrypt — в потоке цикла событий"

    async def test_an_admin_confirmation_is_checked_off_the_loop(self, threads: list[int]) -> None:
        """Подтверждение правки доступа паролем админа (аудит 20.11.2026, №10) — тоже сверка
        bcrypt, и тоже в потоке."""
        await confirm_own_password("пароль-для-теста", hash_password("пароль-для-теста"))

        assert len(threads) == 1, "пароль админа не сверяли"
        assert threading.get_ident() not in threads, "bcrypt — в потоке цикла событий"


class TestAdminConfirmation:
    """Правка доступа и сброс чужого пароля подтверждаются паролем админа (аудит 20.11.2026,
    №10): пропуск без пароля этих действий не открывает."""

    @pytest.mark.parametrize("given", [None, "", "чужой пароль"], ids=["нет", "пусто", "чужой"])
    async def test_without_the_own_password_the_action_is_not_confirmed(
        self, given: str | None
    ) -> None:
        with pytest.raises(NotConfirmedError, match="подтвердите действие своим паролем"):
            await confirm_own_password(given, hash_password("пароль-для-теста"))

    async def test_an_account_without_a_hash_confirms_nothing(self) -> None:
        with pytest.raises(NotConfirmedError):
            await confirm_own_password("пароль-для-теста", None)

    def test_the_refusal_is_not_a_sign_out(self) -> None:
        """Неверный пароль подтверждения сеанса не обрывает: признак свой, а не «входа нет»."""
        assert NotConfirmedError.refusal == "confirm-password"


async def _admin(session: AsyncSession) -> UserModel:
    repository = AccessRepository(session)
    user = await repository.create(
        email="админ@site-sample.com", password="пароль-для-теста", role=UserRole.ADMIN
    )
    await session.commit()
    return user
