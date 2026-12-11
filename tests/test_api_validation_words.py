"""Отказ разбора запроса (422) — по-русски и с именем поля (аудит 10.10.2026, QA №5).

Экран показывает первую строку списка `detail` как есть (`frontend/src/api/client.ts`),
и до этой правки каждый 422 на любом экране шёл по-английски: цена «сто евро» —
«Input should be a valid decimal», а свой текст проверки схемы — с приставкой
«Value error, ». Форма ответа прежняя: `detail` — список с `msg`, `loc` и `type`.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from typing import Any, get_args

import pytest
from backend.api.errors import said_in_russian
from backend.features.core.domain import UserRole
from backend.features.core.models.access import UserModel
from httpx import AsyncClient
from pydantic import AwareDatetime, BaseModel, ValidationError
from pydantic_core import core_schema
from tests.conftest import bearer

MakeUser = Callable[..., Awaitable[UserModel]]
SignIn = Callable[..., Awaitable[str]]


@pytest.fixture
async def admin(make_user: MakeUser, sign_in: SignIn) -> str:
    await make_user("админ@site-sample.com", role=UserRole.ADMIN)
    return await sign_in("админ@site-sample.com")


def _first(response: Any) -> dict[str, Any]:
    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert isinstance(detail, list), detail
    first: dict[str, Any] = detail[0]
    assert {"msg", "loc", "type"} <= set(first), "форма ответа — та, что ждёт экран"
    return first


async def test_a_number_in_words_is_refused_in_russian(client: AsyncClient, admin: str) -> None:
    """Число словами в числовом поле — «нужно число», с именем поля.

    Случай QA — цена в ответе донора словами — с 10.10.2026 разбор схемы не видит: её
    проверяют правила цены руками, отказ 400 словами (`test_api_replies.py`,
    `TestTypedPriceIsChecked`). Здесь — поле, которое по-прежнему число в схеме.
    """
    body = {
        "enabled": False,
        "goal": "Договориться о размещении",
        "tone": "Коротко и вежливо",
        "points": [],
        "price_limit_usd": "сто долларов",
        "stop_topics": [],
    }
    response = await client.post("/api/agent/settings/donors", json=body, headers=bearer(admin))

    first = _first(response)
    assert first["msg"] == "Поле «price_limit_usd»: нужно число"
    assert (first["type"], first["loc"]) == ("decimal_parsing", ["body", "price_limit_usd"])


@pytest.mark.parametrize(
    ("method", "path", "body", "said"),
    [
        (
            "POST",
            "/api/runs/estimate",
            {"country": "us"},
            "Поле «keywords»: обязательно, а в запросе его нет",
        ),
        (
            "POST",
            "/api/runs/estimate",
            {"keywords": ["ключ"], "country": "us", "cap": "сто"},
            "Поле «cap»: нужно целое число",
        ),
        (
            "POST",
            "/api/runs/estimate",
            {"keywords": ["ключ"], "country": "us", "cap": 0},
            "Поле «cap»: нужно не меньше 1",
        ),
        (
            "POST",
            "/api/runs/estimate",
            {"keywords": [], "country": "us"},
            "Поле «keywords»: элементов — не меньше 1",
        ),
        ("GET", "/api/runs?page=0", None, "Поле «page»: нужно не меньше 1"),
        ("GET", "/api/runs?page=первая", None, "Поле «page»: нужно целое число"),
    ],
    ids=["нет поля", "не число", "меньше предела", "пустой список", "адрес", "адрес словами"],
)
async def test_common_refusals_name_the_field_in_russian(
    client: AsyncClient,
    admin: str,
    method: str,
    path: str,
    body: dict[str, Any] | None,
    said: str,
) -> None:
    response = await client.request(method, path, json=body, headers=bearer(admin))

    assert _first(response)["msg"] == said


async def test_a_choice_names_what_is_allowed(client: AsyncClient, admin: str) -> None:
    """Значение не из списка — список словами, «или» вместо «or»."""
    response = await client.get("/api/selection", params={"judge": "robot"}, headers=bearer(admin))

    said = _first(response)["msg"]
    assert said.startswith("Поле «judge»: нужно одно из: "), said
    assert " or " not in said
    assert " или " in said


async def test_not_json_says_so(client: AsyncClient, admin: str) -> None:
    response = await client.post(
        "/api/runs/estimate",
        content="{keywords: ",
        headers={**bearer(admin), "content-type": "application/json"},
    )

    assert _first(response)["msg"] == "Тело запроса — не JSON"


async def test_the_refusal_does_not_echo_what_was_sent(client: AsyncClient) -> None:
    """Аудит 19.11.2026: каждый элемент 422 нёс `input` — присланное как есть, и вход без
    почты отвечал всем телом запроса, с паролем. Экран читает только `msg`
    (`frontend/src/api/client.ts`): эхо присланного не нужно никому, а пароль в ответе
    оседает там, где ответы видны, — консоль браузера, снимок экрана."""
    secret = "пароль-который-не-вернётся"

    response = await client.post("/api/auth/login", json={"password": secret})

    assert _first(response)["msg"] == "Поле «email»: обязательно, а в запросе его нет"
    assert [error for error in response.json()["detail"] if "input" in error] == []
    assert secret not in response.text


async def test_own_text_comes_without_the_english_prefix(
    client: AsyncClient, admin: str, make_user: MakeUser
) -> None:
    """Свой текст проверки схемы (`ValueError`) — как написан: без «Value error, »."""
    target = await make_user("кто-то@site-sample.com")

    response = await client.patch(f"/api/users/{target.id}", json={}, headers=bearer(admin))

    assert _first(response)["msg"] == "Нечего менять: укажите роль, права или активность"


@pytest.mark.parametrize(
    ("error", "said"),
    [
        (
            {"type": "decimal_parsing", "loc": ("body", "price"), "msg": "Input should be ..."},
            "Поле «price»: нужно число",
        ),
        (
            {"type": "string_too_long", "loc": ("body", "subject"), "msg": "String should ...",
             "ctx": {"max_length": 512}},
            "Поле «subject»: знаков — не больше 512",
        ),
        (
            {"type": "too_long", "loc": ("body", "keywords"), "msg": "List should ...",
             "ctx": {"field_type": "List", "max_length": 500, "actual_length": 501}},
            "Поле «keywords»: элементов — не больше 500, пришло 501",
        ),
        (
            {"type": "string_too_short", "loc": ("body", "items", 2, "name"), "msg": "...",
             "ctx": {"min_length": 3}},
            "Поле «items[2].name»: знаков — не меньше 3",
        ),
        (
            {"type": "greater_than", "loc": ("query", "limit"), "msg": "...", "ctx": {"gt": 0}},
            "Поле «limit»: нужно больше 0",
        ),
        (
            {"type": "model_attributes_type", "loc": ("body",), "msg": "Input should be ..."},
            "Тело запроса: нужен объект",
        ),
        (
            {"type": "value_error", "loc": ("body", "email"),
             "msg": "Value error, The email address is not valid."},
            "Поле «email»: значение не подходит",
        ),
        (
            {"type": "brand_new_check", "loc": ("body", "x"), "msg": "Something odd happened"},
            "Поле «x»: значение не подходит",
        ),
        (
            {"type": "greater_than", "loc": ("body", "x"), "msg": "...", "ctx": {}},
            "Поле «x»: значение не подходит",
        ),
        (
            {"type": "depth_out_of_range", "loc": ("body", "depth_pages"),
             "msg": "Глубина выдачи — от 10 до 100 результатов на ключ"},
            "Глубина выдачи — от 10 до 100 результатов на ключ",
        ),
    ],
    ids=["число", "длинная строка", "длинный список", "вложенное поле", "больше нуля",
         "тело целиком", "чужой ValueError", "незнакомый тип", "нет подстановки", "свой текст"],
)  # fmt: skip
def test_every_refusal_reads_in_russian(error: dict[str, Any], said: str) -> None:
    """Знакомый тип — фразой, незнакомый и чужой английский текст — общими словами
    с именем поля, свой русский текст — как есть."""
    assert said_in_russian(error) == said


#: Отказы семейства дат и времени — все, что знает установленный pydantic.
DATED = [
    kind for kind in get_args(core_schema.ErrorType) if re.search(r"date|time|zone|delta", kind)
]


@pytest.mark.parametrize("kind", DATED)
def test_no_date_or_time_refusal_is_left_without_words(kind: str) -> None:
    """Тип дат и времени без строки в таблице — общие слова «значение не подходит» (20.10.2026:
    «abc» в поле даты-времени — `datetime_from_date_parsing`, которого в таблице не было).
    Новый тип в следующей версии pydantic покраснеет здесь, а не на экране."""
    error = {"type": kind, "loc": ("body", "at"), "msg": "Input should be ..."}
    assert said_in_russian(error) != "Поле «at»: значение не подходит"


class _Stamped(BaseModel):
    at: AwareDatetime


@pytest.mark.parametrize("raw", ["abc", "2026-02-30", "1e3"])
def test_a_broken_datetime_says_what_is_needed(raw: str) -> None:
    """Живой разбор pydantic, а не выдуманный отказ: тип — тот, что приходит на самом деле."""
    with pytest.raises(ValidationError) as caught:
        _Stamped.model_validate({"at": raw})
    error = caught.value.errors()[0]
    assert error["type"] in DATED, error["type"]
    assert said_in_russian(dict(error)) == "Поле «at»: нужны дата и время"
