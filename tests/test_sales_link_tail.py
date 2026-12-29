"""Полные Telegram-ссылки и видимое содержимое записей базы знаний продаж."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

import pytest
from backend.features.core.models.access import UserModel
from backend.features.sales import kb
from backend.features.sales.agent import judge_rules, reading
from backend.features.sales.agent.facts import Context
from backend.features.sales.agent.moves import Cta
from httpx import AsyncClient
from tests.conftest import bearer

MakeUser = Callable[..., Awaitable[UserModel]]
SignIn = Callable[..., Awaitable[str]]
KB = "/api/sales/kb"
ALLOWED = "t.me/Team"
CONTEXT = Context(links={"telegram": ALLOWED}, cta=(Cta.TELEGRAM, ALLOWED))
ENTRY = {"kind": "brief", "language": "ru", "title": "Студия", "text": "Описание студии."}


@pytest.mark.parametrize(
    "link",
    [
        "t.me/Team/old",
        "t.me/Team?start=1",
        "telegram.me/Team/old?start=1",
        "t.me/Team#other",
        "t.me/Team/old.name?start=one&ref=two",
    ],
)
def test_telegram_prefix_does_not_authorize_another_link(link: str) -> None:
    draft = f"Спасибо за вопрос. Продолжим в Telegram: {link}."
    assert reading.links_in(draft) == [link]
    assert reading.normalized(link) != reading.normalized(ALLOWED)
    assert judge_rules.foreign_links(draft, allowed=[ALLOWED]) == [
        f"ссылка не из настроек отправителя: {link} — оставьте только сайт, созвон или "
        "Telegram из настроек"
    ]
    assert judge_rules.cta_problems(draft, CONTEXT) == [
        f"призыв без ссылки из настроек — нужна эта: {ALLOWED}"
    ]
    assert reading.numbers_in(draft) == set()


@pytest.mark.parametrize("ending", [".", ",", ")", ").", ",)"])
@pytest.mark.parametrize("link", ["t.me/Team", "telegram.me/Team", "https://t.me/Team"])
def test_sentence_punctuation_keeps_the_allowed_telegram_link(link: str, ending: str) -> None:
    draft = f"Продолжим в Telegram: {link}{ending}"
    assert reading.links_in(draft) == [link]
    assert judge_rules.foreign_links(draft, allowed=[ALLOWED]) == []
    assert judge_rules.cta_problems(draft, CONTEXT) == []


def test_exact_telegram_path_and_query_can_be_allowed() -> None:
    link = "t.me/Team/News?start=AbC"
    draft = f"Подробнее в Telegram: ({link})."
    assert reading.links_in(draft) == [link]
    assert judge_rules.foreign_links(draft, allowed=[f"https://{link}"]) == []
    assert judge_rules.foreign_links(draft, allowed=[link.lower()])


@pytest.fixture
async def headers(make_user: MakeUser, sign_in: SignIn) -> dict[str, str]:
    address = "seller@link-check.example.test"
    await make_user(address, permissions={"send": True})
    return bearer(await sign_in(address))


@pytest.mark.parametrize(("field", "reason"), [("title", "нет заголовка"), ("text", "нет текста")])
@pytest.mark.parametrize("value", ["\u200b", "\ufeff", " \u200b\t\ufeff\n "])
async def test_invisible_field_cannot_create_a_record(
    client: AsyncClient, headers: dict[str, str], field: str, reason: str, value: str
) -> None:
    before = await client.get(KB, headers=headers)
    assert before.status_code == 200
    assert before.json()["rows"] == []

    refused = await client.post(KB, json=ENTRY | {field: value}, headers=headers)

    assert refused.status_code == 400, refused.text
    assert refused.json()["detail"].startswith(reason)
    after = await client.get(KB, headers=headers)
    assert after.status_code == 200
    assert after.json()["rows"] == []
    assert after.json()["version"] == before.json()["version"]


@pytest.mark.parametrize(("field", "reason"), [("title", "нет заголовка"), ("text", "нет текста")])
@pytest.mark.parametrize("value", ["\u200b", "\ufeff", " \u200b\t\ufeff\n "])
async def test_invisible_edit_keeps_the_existing_record(
    client: AsyncClient, headers: dict[str, str], field: str, reason: str, value: str
) -> None:
    created = await client.post(KB, json=ENTRY, headers=headers)
    assert created.status_code == 201, created.text
    card = created.json()
    before = await client.get(KB, headers=headers)
    assert before.status_code == 200
    assert before.json()["rows"] == [card]

    refused = await client.patch(
        f"{KB}/{card['id']}", json={field: value, "active": False}, headers=headers
    )

    assert refused.status_code == 400, refused.text
    assert refused.json()["detail"].startswith(reason)
    after = await client.get(KB, headers=headers)
    assert after.status_code == 200
    assert after.json()["rows"] == [card]
    assert after.json()["version"] == before.json()["version"]


def test_invisible_characters_inside_visible_content_are_preserved() -> None:
    title = "Технический\u200b аудит"
    text = "Описание\ufeff услуги."
    item = kb.entry(kind="service", language="ru", title=title, text=text)
    assert (item.title, item.text) == (title, text)
