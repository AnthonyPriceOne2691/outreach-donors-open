"""Учётки по HTTP: кто пускается в раздел и что там можно.

Права проверяются таблицей, а не примерами: на каждый маршрут раздела
проверяется, что без входа он отвечает «нужен вход», оператору —
«недоступно», а админу работает. Отдельный тест сверяет таблицу с самим
приложением — иначе новая ручка однажды уедет без проверки прав, и
заметят это по факту.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from backend.features.core.domain import AuditAction, UserRole
from backend.features.core.models.access import AuditLogModel, UserModel
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from tests.conftest import bearer

MakeUser = Callable[..., Awaitable[UserModel]]
SignIn = Callable[..., Awaitable[str]]

#: Пароль админа, которым он подтверждает правку доступа и сброс чужого пароля (аудит
#: 20.11.2026, №10): учётки тестов заводятся с ним (`make_user`).
CONFIRMED = {"current_password": "пароль-для-теста"}

#: Отказ без пароля админа или с чужим.
NOT_CONFIRMED = "Неверный пароль — подтвердите действие своим паролем"

#: Маршруты раздела учёток: метод, путь с местом под номер, тело.
USER_ROUTES: list[tuple[str, str, dict[str, Any] | None]] = [
    ("GET", "/api/users", None),
    ("POST", "/api/users", {"email": "ещё-один@site-sample.com", "role": "operator"}),
    ("PATCH", "/api/users/{id}", {"is_active": False, **CONFIRMED}),
    ("POST", "/api/users/{id}/password", CONFIRMED),
    ("POST", "/api/users/{id}/totp/reset", CONFIRMED),
]


@pytest.fixture
async def admin_token(make_user: MakeUser, sign_in: SignIn) -> str:
    await make_user("админ@site-sample.com", role=UserRole.ADMIN)
    return await sign_in("админ@site-sample.com")


@pytest.fixture
async def operator_token(make_user: MakeUser, sign_in: SignIn) -> str:
    await make_user("оператор@site-sample.com", role=UserRole.OPERATOR)
    return await sign_in("оператор@site-sample.com")


@pytest.fixture
async def target(make_user: MakeUser) -> UserModel:
    return await make_user("подопытный@site-sample.com", role=UserRole.OPERATOR)


class TestWhoIsLetIn:
    """Матрица прав: одна и та же проверка на каждом маршруте раздела."""

    @pytest.mark.parametrize(("method", "path", "body"), USER_ROUTES)
    async def test_without_pass_nobody(
        self,
        client: AsyncClient,
        target: UserModel,
        method: str,
        path: str,
        body: dict[str, Any] | None,
    ) -> None:
        response = await client.request(method, path.format(id=target.id), json=body)
        assert response.status_code == 403

    @pytest.mark.parametrize(("method", "path", "body"), USER_ROUTES)
    async def test_operator_is_refused(
        self,
        client: AsyncClient,
        operator_token: str,
        target: UserModel,
        method: str,
        path: str,
        body: dict[str, Any] | None,
    ) -> None:
        response = await client.request(
            method, path.format(id=target.id), json=body, headers=bearer(operator_token)
        )
        assert response.status_code == 403
        # Отказ называет право, а не «нет прав»: иначе через полгода никто не ответит,
        # чего именно не хватает человеку. И словами окна прав, а не кодом (проверка прода
        # 10.10.2026): экран показывает отказ как есть. Признак отказа — заголовком: по нему
        # экран перечитывает «кто я», и меню убирает раздел, которого больше нет.
        assert "«заводить учётки»" in response.json()["detail"]
        assert "users" not in response.json()["detail"]
        assert response.headers["X-Access-Refusal"] == "permission"

    @pytest.mark.parametrize(("method", "path", "body"), USER_ROUTES)
    async def test_admin_is_let_in(
        self,
        client: AsyncClient,
        admin_token: str,
        target: UserModel,
        method: str,
        path: str,
        body: dict[str, Any] | None,
    ) -> None:
        response = await client.request(
            method, path.format(id=target.id), json=body, headers=bearer(admin_token)
        )
        assert response.status_code not in (401, 403), response.text

    async def test_table_covers_every_route(self, api_app: FastAPI) -> None:
        """Таблица сверяется с приложением: маршрут без строки в таблице —
        это маршрут, права которого никто не проверял."""
        # Список берётся из схемы OpenAPI, а не из внутренностей приложения:
        # схема — то же самое, что видит клиент, и она не меняется от версии
        # к версии вместе с устройством маршрутизатора.
        in_app = {
            (method.upper(), path)
            for path, methods in api_app.openapi()["paths"].items()
            if path.startswith("/api/users")
            for method in methods
        }
        in_table = {(method, path.replace("{id}", "{user_id}")) for method, path, _ in USER_ROUTES}
        assert in_app == in_table


class TestCreate:
    async def test_new_user_gets_one_time_password_and_must_change_it(
        self, client: AsyncClient, admin_token: str, sign_in: SignIn
    ) -> None:
        response = await client.post(
            "/api/users",
            json={"email": "Новичок@Site-sample.com", "role": "operator"},
            headers=bearer(admin_token),
        )

        assert response.status_code == 201, response.text
        body = response.json()
        assert body["user"]["email"] == "новичок@site-sample.com"
        assert body["user"]["must_change_password"] is True
        # Пароль показан один раз — и он работает.
        token = await sign_in("новичок@site-sample.com", body["password"])
        assert (await client.get("/api/auth/me", headers=bearer(token))).status_code == 200

    @pytest.mark.parametrize("path", ["/api/users", "/api/users/{id}/password"])
    async def test_one_time_password_comes_with_its_term(
        self,
        client: AsyncClient,
        admin_token: str,
        target: UserModel,
        monkeypatch: pytest.MonkeyPatch,
        path: str,
    ) -> None:
        """Аудит 20.11.2026: разовый пароль живёт срок — админ узнаёт о нём, когда выдаёт
        пароль, а не от сотрудника, которого не пустило."""
        monkeypatch.setattr("backend.config.access.ONE_TIME_TTL_HOURS", 72)
        body = {"email": "новичок@team.example.test", "role": "operator"}

        # Сброс чужого пароля — с паролем админа (`CONFIRMED`), заведение — без него.
        response = await client.post(
            path.format(id=target.id),
            json=body if path == "/api/users" else CONFIRMED,
            headers=bearer(admin_token),
        )

        assert response.status_code in (200, 201), response.text
        assert "действует 72 ч" in response.json()["note"]

    async def test_second_user_with_the_same_email_refused(
        self, client: AsyncClient, admin_token: str, target: UserModel
    ) -> None:
        response = await client.post(
            "/api/users",
            json={"email": target.email, "role": "operator"},
            headers=bearer(admin_token),
        )
        assert response.status_code == 409
        assert "уже существует" in response.json()["detail"]

    async def test_creation_is_written_down_with_its_author(
        self, client: AsyncClient, session: AsyncSession, admin_token: str
    ) -> None:
        await client.post(
            "/api/users",
            json={"email": "новичок@site-sample.com", "role": "operator"},
            headers=bearer(admin_token),
        )

        # Порядок задаётся явно. Без него «последняя строка» — это та,
        # которую вернул планировщик: тест зеленел годами и мигнул
        # красным, когда в той же транзакции прибавилось строк.
        rows = await session.execute(
            select(AuditLogModel)
            .where(AuditLogModel.action == AuditAction.USER_CREATED)
            .order_by(AuditLogModel.id)
        )
        record = rows.scalars().all()[-1]
        assert record.user_id is not None  # автор известен — это не команда из консоли

    async def test_a_password_in_the_body_is_refused_not_dropped(
        self, client: AsyncClient, admin_token: str
    ) -> None:
        """Пароль учётки выдаёт система разовым (`NewUser`), а присланный админом молча
        отбрасывался — и выглядел принятым (аудит 19.11.2026). Теперь отказ словами, без эха
        присланного, и учётка не заводится."""
        response = await client.post(
            "/api/users",
            json={
                "email": "новичок@team.example.test",
                "role": "operator",
                "password": "придуманный-админом",
            },
            headers=bearer(admin_token),
        )

        assert response.status_code == 422, response.text
        assert response.json()["detail"][0]["msg"] == "Поле «password»: такого поля нет"
        assert "придуманный-админом" not in response.text
        listed = await client.get("/api/users", headers=bearer(admin_token))
        assert "новичок@team.example.test" not in listed.text


class TestChangeAccess:
    async def test_pointed_right_is_given_and_taken_back(
        self, client: AsyncClient, admin_token: str, target: UserModel, sign_in: SignIn
    ) -> None:
        given = await client.patch(
            f"/api/users/{target.id}",
            json={"permissions": {"send": True}, **CONFIRMED},
            headers=bearer(admin_token),
        )
        assert given.status_code == 200, given.text
        assert "send" in given.json()["permissions"]
        assert given.json()["overrides"] == {"send": True}

        taken = await client.patch(
            f"/api/users/{target.id}",
            json={"permissions": {}, **CONFIRMED},
            headers=bearer(admin_token),
        )
        assert "send" not in taken.json()["permissions"]

    async def test_right_can_be_taken_below_the_role(
        self, client: AsyncClient, admin_token: str, target: UserModel
    ) -> None:
        """Исключения работают в обе стороны: у оператора можно отобрать
        то, что даёт роль, не заводя третью роль."""
        response = await client.patch(
            f"/api/users/{target.id}",
            json={"permissions": {"run": False}, **CONFIRMED},
            headers=bearer(admin_token),
        )
        assert response.status_code == 200, response.text
        assert "run" not in response.json()["permissions"]

    async def test_unknown_action_refused_by_name(
        self, client: AsyncClient, admin_token: str, target: UserModel
    ) -> None:
        response = await client.patch(
            f"/api/users/{target.id}",
            json={"permissions": {"снд": True}},
            headers=bearer(admin_token),
        )
        assert response.status_code == 422
        assert "снд" in response.text

    async def test_empty_patch_refused(
        self, client: AsyncClient, admin_token: str, target: UserModel
    ) -> None:
        response = await client.patch(
            f"/api/users/{target.id}", json={}, headers=bearer(admin_token)
        )
        assert response.status_code == 422

    async def test_a_misspelt_field_next_to_a_role_is_refused_not_dropped(
        self, client: AsyncClient, admin_token: str, target: UserModel
    ) -> None:
        """`is_activ` рядом с ролью молча отбрасывался: роль менялась, а учётка оставалась
        включённой, хотя запрос её выключал (аудит 19.11.2026). Теперь отказ словами, и не
        меняется ничего."""
        response = await client.patch(
            f"/api/users/{target.id}",
            json={"role": "admin", "is_activ": False},
            headers=bearer(admin_token),
        )

        assert response.status_code == 422, response.text
        assert response.json()["detail"][0]["msg"] == "Поле «is_activ»: такого поля нет"
        cards = (await client.get("/api/users", headers=bearer(admin_token))).json()
        assert next(card for card in cards if card["id"] == target.id)["role"] == "operator"

    async def test_unknown_user_is_not_found(self, client: AsyncClient, admin_token: str) -> None:
        response = await client.patch(
            "/api/users/9999", json={"is_active": False, **CONFIRMED}, headers=bearer(admin_token)
        )
        assert response.status_code == 404

    async def test_disabled_user_cannot_get_in(
        self, client: AsyncClient, admin_token: str, target: UserModel
    ) -> None:
        await client.patch(
            f"/api/users/{target.id}",
            json={"is_active": False, **CONFIRMED},
            headers=bearer(admin_token),
        )
        response = await client.post(
            "/api/auth/login", json={"email": target.email, "password": "пароль-для-теста"}
        )
        assert response.status_code == 400


class TestSelfLockout:
    """Сервис не должен оставаться без того, кто может впустить человека."""

    async def test_admin_cannot_disable_himself(
        self, client: AsyncClient, admin_token: str, make_user: MakeUser
    ) -> None:
        me = (await client.get("/api/auth/me", headers=bearer(admin_token))).json()
        await make_user("второй-админ@site-sample.com", role=UserRole.ADMIN)

        response = await client.patch(
            f"/api/users/{me['id']}",
            json={"is_active": False, **CONFIRMED},
            headers=bearer(admin_token),
        )

        assert response.status_code == 409
        assert "самого себя" in response.json()["detail"]

    async def test_admin_cannot_reset_his_own_password(
        self, client: AsyncClient, admin_token: str
    ) -> None:
        """Сброс себе выдавал пароль без старого — в обход «свой меняется только со старым», —
        а теперь закрыл бы и свой сеанс раньше, чем окно покажет разовый."""
        me = (await client.get("/api/auth/me", headers=bearer(admin_token))).json()

        response = await client.post(
            f"/api/users/{me['id']}/password", json=CONFIRMED, headers=bearer(admin_token)
        )

        assert response.status_code == 409
        assert "меняют со старым" in response.json()["detail"]
        # Ничего не сменилось: сеанс жив, пароль прежний.
        assert (await client.get("/api/users", headers=bearer(admin_token))).status_code == 200

    async def test_admin_cannot_take_his_own_users_right(
        self, client: AsyncClient, admin_token: str
    ) -> None:
        """Сценарий аудита 10.10.2026: единственный админ снимает с себя «заводить
        учётки» точечным правом. Было 200 — и дальше раздел учёток отвечал 403 всем."""
        me = (await client.get("/api/auth/me", headers=bearer(admin_token))).json()

        response = await client.patch(
            f"/api/users/{me['id']}",
            json={"permissions": {"users": False}, **CONFIRMED},
            headers=bearer(admin_token),
        )

        assert response.status_code == 409
        assert "самого себя" in response.json()["detail"]
        assert (await client.get("/api/users", headers=bearer(admin_token))).status_code == 200

    async def test_last_admin_cannot_be_demoted(
        self, client: AsyncClient, admin_token: str, make_user: MakeUser, sign_in: SignIn
    ) -> None:
        """Второй админ разжалует первого, оставаясь единственным, —
        отказ по счёту действующих админов, а не по имени."""
        first = (await client.get("/api/auth/me", headers=bearer(admin_token))).json()
        await make_user("второй-админ@site-sample.com", role=UserRole.ADMIN)
        second_token = await sign_in("второй-админ@site-sample.com")

        demoted = await client.patch(
            f"/api/users/{first['id']}",
            json={"role": "operator", **CONFIRMED},
            headers=bearer(second_token),
        )
        assert demoted.status_code == 200, demoted.text

        last = await client.get("/api/auth/me", headers=bearer(second_token))
        response = await client.patch(
            f"/api/users/{last.json()['id']}",
            json={"role": "operator", **CONFIRMED},
            headers=bearer(second_token),
        )
        assert response.status_code == 409


class TestReset:
    async def test_reset_gives_a_new_one_time_password(
        self, client: AsyncClient, admin_token: str, target: UserModel, sign_in: SignIn
    ) -> None:
        response = await client.post(
            f"/api/users/{target.id}/password", json=CONFIRMED, headers=bearer(admin_token)
        )

        assert response.status_code == 200, response.text
        password = response.json()["password"]
        assert response.json()["user"]["must_change_password"] is True
        old = await client.post(
            "/api/auth/login", json={"email": target.email, "password": "пароль-для-теста"}
        )
        assert old.status_code == 400
        await sign_in(target.email, password)

    async def test_reset_closes_the_session_already_open(
        self, client: AsyncClient, admin_token: str, target: UserModel, sign_in: SignIn
    ) -> None:
        """Проверка прода 10.10.2026: окно сброса обещало «старый перестанет действовать»,
        а пропуск, выданный до сброса, открывал данные до конца суток — и снова, едва
        человек сменит разовый пароль. Теперь пропуск выдан до сброса — не действует."""
        open_session = await sign_in(target.email)

        reset = await client.post(
            f"/api/users/{target.id}/password", json=CONFIRMED, headers=bearer(admin_token)
        )
        assert reset.status_code == 200, reset.text

        refused = await client.get("/api/auth/me", headers=bearer(open_session))
        assert refused.status_code == 403
        assert "Пароль учётки сменили" in refused.json()["detail"]

        # И после смены разового — тоже: пропуск закрыт навсегда, а не до смены.
        fresh = await sign_in(target.email, reset.json()["password"])
        changed = await client.post(
            "/api/auth/password",
            headers=bearer(fresh),
            json={"current": reset.json()["password"], "new": "три слова подряд длиннее"},
        )
        assert changed.status_code == 200, changed.text
        assert (await client.get("/api/donors", headers=bearer(open_session))).status_code == 403
        mine = await client.get("/api/auth/me", headers=bearer(changed.json()["token"]))
        assert mine.status_code == 200

    async def test_admin_session_is_not_touched_by_resetting_another(
        self, client: AsyncClient, admin_token: str, target: UserModel
    ) -> None:
        await client.post(
            f"/api/users/{target.id}/password", json=CONFIRMED, headers=bearer(admin_token)
        )

        assert (await client.get("/api/users", headers=bearer(admin_token))).status_code == 200

    async def test_journal_names_the_admin_not_the_owner(
        self,
        client: AsyncClient,
        session: AsyncSession,
        admin_token: str,
        target: UserModel,
    ) -> None:
        """«Сотрудник сменил себе пароль» и «админ выдал новый» — разные
        события, и второе интересно ровно при разборе доступа."""
        me = (await client.get("/api/auth/me", headers=bearer(admin_token))).json()

        await client.post(
            f"/api/users/{target.id}/password", json=CONFIRMED, headers=bearer(admin_token)
        )

        rows = await session.execute(
            select(AuditLogModel).where(AuditLogModel.action == AuditAction.PASSWORD_CHANGED)
        )
        record = rows.scalars().all()[-1]
        assert record.user_id == me["id"]
        assert record.target == f"user:{target.id}"


class TestConfirmation:
    """Правка доступа и сброс чужого пароля — только с паролем админа (аудит 20.11.2026, №10):
    украденный пропуск админа без пароля не выдаёт себе прав, не отключает хозяина и не
    сбрасывает чужой пароль, чтобы войти по разовому. Отказ — 403 словами, и не меняется ничего:
    ни учётка, ни журнал действий."""

    @pytest.mark.parametrize(
        "body",
        [{"role": "admin"}, {"role": "admin", "current_password": "мимо"}],
        ids=["без пароля", "чужой пароль"],
    )
    async def test_a_patch_without_the_own_password_changes_nothing(
        self,
        client: AsyncClient,
        session: AsyncSession,
        admin_token: str,
        target: UserModel,
        body: dict[str, Any],
    ) -> None:
        response = await client.patch(
            f"/api/users/{target.id}", json=body, headers=bearer(admin_token)
        )

        assert response.status_code == 403, response.text
        assert response.json()["detail"] == NOT_CONFIRMED
        # Признак свой: это не «входа нет» — сеанс админа цел, и экран не ведёт на вход.
        assert response.headers["X-Access-Refusal"] == "confirm-password"
        cards = (await client.get("/api/users", headers=bearer(admin_token))).json()
        assert next(card for card in cards if card["id"] == target.id)["role"] == "operator"
        assert AuditAction.USER_UPDATED not in await _actions(session)

    @pytest.mark.parametrize(
        "body",
        [None, {}, {"current_password": "мимо"}],
        ids=["без тела", "без пароля", "чужой пароль"],
    )
    async def test_a_reset_without_the_own_password_changes_nothing(
        self,
        client: AsyncClient,
        session: AsyncSession,
        admin_token: str,
        target: UserModel,
        sign_in: SignIn,
        body: dict[str, Any] | None,
    ) -> None:
        response = await client.post(
            f"/api/users/{target.id}/password", json=body, headers=bearer(admin_token)
        )

        assert response.status_code == 403, response.text
        assert response.json()["detail"] == NOT_CONFIRMED
        assert "password" not in response.json()
        # Пароль учётки прежний — вход по нему работает; сброса нет и в журнале.
        await sign_in(target.email)
        assert AuditAction.PASSWORD_CHANGED not in await _actions(session)

    async def test_guessing_the_admin_password_runs_out(
        self, client: AsyncClient, admin_token: str, target: UserModel
    ) -> None:
        """Подбор пароля админа его же пропуском — с пределом, как у смены своего пароля
        (предел тестов — пять в минуту): иначе украденный пропуск подбирал бы пароль без счёта,
        а с паролем — и вход."""
        wrong = {"is_active": False, "current_password": "мимо"}
        codes = [
            (
                await client.patch(
                    f"/api/users/{target.id}", json=wrong, headers=bearer(admin_token)
                )
            ).status_code
            for _ in range(6)
        ]
        right = await client.patch(
            f"/api/users/{target.id}",
            json={"is_active": False, **CONFIRMED},
            headers=bearer(admin_token),
        )

        assert codes == [403] * 5 + [429]
        assert right.status_code == 429, "исчерпано — не проверяется и верный"
        cards = (await client.get("/api/users", headers=bearer(admin_token))).json()
        assert next(card for card in cards if card["id"] == target.id)["is_active"] is True


async def _actions(session: AsyncSession) -> list[AuditAction]:
    rows = await session.execute(select(AuditLogModel.action))
    return list(rows.scalars().all())
