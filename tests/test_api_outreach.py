"""Рассылка и диалоги по HTTP: кто пускается и что видно.

Права здесь проверяются так же таблицей, как и в разделе учёток:
маршрут без строки в таблице — это маршрут, права которого никто
не проверял.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from backend.config import outreach as cfg
from backend.features.access.permissions import PERMISSION_TITLES
from backend.features.core.domain import (
    ContactSource,
    MessageStatus,
    Permission,
    ReplyKind,
    SenderStatus,
    Stage,
    UserRole,
)
from backend.features.core.models.access import UserModel
from backend.features.core.models.domain import DomainModel
from backend.features.core.models.donor import ContactModel
from backend.features.core.models.outreach import (
    CampaignModel,
    MessageModel,
    ReplyModel,
    SenderModel,
    ThreadModel,
)
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from tests.conftest import bearer

MakeUser = Callable[..., Awaitable[UserModel]]
SignIn = Callable[..., Awaitable[str]]

NOW = datetime.now(UTC)

OUTREACH_ROUTES: list[tuple[str, str, dict[str, Any] | None, str]] = [
    ("GET", "/api/senders", None, "view"),
    ("POST", "/api/senders/{sender}/enable", None, "senders"),
    ("POST", "/api/senders/{sender}/disable", {"reason": "проверка"}, "senders"),
    ("GET", "/api/threads", None, "view"),
    ("GET", "/api/threads/{thread}", None, "view"),
    ("POST", "/api/threads/{thread}/answer", {"reply_id": 999_999, "body": "Thanks"}, "send"),
    ("POST", "/api/threads/{thread}/replies/{reply}/draft", None, "send"),
    # Файл к ответу уходит наружу письмом: приложить и убрать — то же право, что ответить.
    ("POST", "/api/threads/{thread}/files", None, "send"),
    ("DELETE", "/api/threads/{thread}/files/{file}", None, "send"),
]


@pytest.fixture
async def sender(session: AsyncSession) -> SenderModel:
    model = SenderModel(
        domain="mail-one.example.test",
        email="outreach@mail-one.example.test",
        stage=Stage.DONORS,
        daily_cap=20,
        status=SenderStatus.FREE,
        enabled=True,
        # Разгон начат и пройден: ступень — от первого письма после старта.
        warmup_started_at=NOW - timedelta(days=30),
        warmup_first_sent_at=NOW - timedelta(days=30),
    )
    session.add(model)
    await session.commit()
    return model


@pytest.fixture
async def thread(session: AsyncSession) -> ThreadModel:
    domain = DomainModel(host="donor.example.test")
    campaign = CampaignModel(stage=Stage.DONORS, name="Проверка", status="running")
    session.add_all([domain, campaign])
    await session.flush()

    contact = ContactModel(
        domain_id=domain.id, email="editor@donor.example.test", source=ContactSource.PAGE
    )
    session.add(contact)
    await session.flush()

    model = ThreadModel(domain_id=domain.id, campaign_id=campaign.id, contact_id=contact.id)
    session.add(model)
    await session.flush()

    session.add(
        MessageModel(
            campaign_id=campaign.id,
            thread_id=model.id,
            domain_id=domain.id,
            contact_id=contact.id,
            step=0,
            status=MessageStatus.DELIVERED,
            subject="Стоимость размещения",
            body="Здравствуйте!",
            sent_at=NOW - timedelta(days=3),
            idempotency_key="test:donor.example.test:0",
        )
    )
    session.add(
        ReplyModel(
            thread_id=model.id,
            kind=ReplyKind.HUMAN,
            raw_body="Размещение — 250 EUR.",
            price_white=250,
            currency="EUR",
            confidence=0.9,
        )
    )
    await session.commit()
    return model


async def _sent_letters(
    session: AsyncSession,
    sender: SenderModel,
    *,
    count: int,
    when: datetime | None = None,
) -> None:
    """Письма, отправленные с этого ящика. Дневной расход считается по ним."""
    moment = when or NOW
    campaign = CampaignModel(stage=Stage.DONORS, name="Расход", status="running")
    session.add(campaign)
    await session.flush()

    for number in range(count):
        host = f"spent-{number}.example.test"
        domain = DomainModel(host=host)
        session.add(domain)
        await session.flush()
        session.add(
            MessageModel(
                campaign_id=campaign.id,
                domain_id=domain.id,
                step=0,
                status=MessageStatus.SENT,
                sender_id=sender.id,
                sent_at=moment,
                idempotency_key=f"donors:{host}:0",
            )
        )
    await session.commit()


@pytest.fixture
async def admin_token(make_user: MakeUser, sign_in: SignIn) -> str:
    await make_user("админ@site-sample.com", role=UserRole.ADMIN)
    return await sign_in("админ@site-sample.com")


@pytest.fixture
async def operator_token(make_user: MakeUser, sign_in: SignIn) -> str:
    await make_user("оператор@site-sample.com", role=UserRole.OPERATOR)
    return await sign_in("оператор@site-sample.com")


def _path(template: str, sender: SenderModel, thread: ThreadModel) -> str:
    # Ответа и файла с таким номером нет: проверяется право, а не сам черновик или файл.
    return template.format(sender=sender.id, thread=thread.id, reply=999_999, file=999_999)


class TestWhoIsLetIn:
    @pytest.mark.parametrize(("method", "path", "body", "permission"), OUTREACH_ROUTES)
    async def test_without_pass_nobody(
        self,
        client: AsyncClient,
        sender: SenderModel,
        thread: ThreadModel,
        method: str,
        path: str,
        body: dict[str, Any] | None,
        permission: str,
    ) -> None:
        response = await client.request(method, _path(path, sender, thread), json=body)
        assert response.status_code == 403

    @pytest.mark.parametrize(("method", "path", "body", "permission"), OUTREACH_ROUTES)
    async def test_operator_sees_threads_but_not_senders(
        self,
        client: AsyncClient,
        operator_token: str,
        sender: SenderModel,
        thread: ThreadModel,
        method: str,
        path: str,
        body: dict[str, Any] | None,
        permission: str,
    ) -> None:
        """Диалоги и просмотр доменов оператору положены, переключать домены — нет:
        включённый заново домен начинает разгон, и ошибка стоит репутации. Ответ в
        переписке — письмо наружу, и право на него то же, что у отправки."""
        response = await client.request(
            method, _path(path, sender, thread), json=body, headers=bearer(operator_token)
        )

        if permission in ("senders", "send"):
            assert response.status_code == 403
            # Сервер называет право словами окна прав, а не кодом: отказ экран показывает
            # как есть, не переводя (проверка прода 10.10.2026).
            assert f"«{PERMISSION_TITLES[Permission(permission)]}»" in response.json()["detail"]
        else:
            assert response.status_code == 200, response.text

    @pytest.mark.parametrize(("method", "path", "body", "permission"), OUTREACH_ROUTES)
    async def test_admin_is_let_in(
        self,
        client: AsyncClient,
        admin_token: str,
        sender: SenderModel,
        thread: ThreadModel,
        method: str,
        path: str,
        body: dict[str, Any] | None,
        permission: str,
    ) -> None:
        response = await client.request(
            method, _path(path, sender, thread), json=body, headers=bearer(admin_token)
        )
        assert response.status_code not in (401, 403), response.text

    async def test_table_covers_every_route(self, api_app: FastAPI) -> None:
        in_app = {
            (method.upper(), path)
            for path, methods in api_app.openapi()["paths"].items()
            if path.startswith(("/api/senders", "/api/threads"))
            for method in methods
        }
        in_table = {
            (
                method,
                path.replace("{sender}", "{sender_id}")
                .replace("{thread}", "{thread_id}")
                .replace("{reply}", "{reply_id}")
                .replace("{file}", "{file_id}"),
            )
            for method, path, _, _ in OUTREACH_ROUTES
        }
        assert in_app == in_table


class TestSenders:
    async def test_operator_sees_the_screen_but_cannot_switch(
        self, client: AsyncClient, operator_token: str, sender: SenderModel
    ) -> None:
        """Смотреть — каждому, кто видит базу; включить и выключить — только с правом `senders`."""
        shown = await client.get("/api/senders", headers=bearer(operator_token))
        off = await client.post(
            f"/api/senders/{sender.id}/disable",
            json={"reason": "проверка"},
            headers=bearer(operator_token),
        )
        on = await client.post(f"/api/senders/{sender.id}/enable", headers=bearer(operator_token))

        assert shown.status_code == 200, shown.text
        assert [box["id"] for box in shown.json()["senders"]] == [sender.id]
        assert (off.status_code, on.status_code) == (403, 403)

    async def test_warmup_is_shown_with_both_numbers(
        self,
        client: AsyncClient,
        admin_token: str,
        sender: SenderModel,
        session: AsyncSession,
    ) -> None:
        """«Отправлено 7 из 20» врёт на разгоне: потолок дня и дневной кап —
        разные числа, и отдаются оба.

        Дневной расход при этом считается по письмам, а не по полю: поле
        было, и обнулять его было некому — ящик упирался бы в кап навсегда.
        Поэтому семь писем здесь настоящие.
        """
        await _sent_letters(session, sender, count=7)

        response = await client.get("/api/senders", headers=bearer(admin_token))

        card = response.json()["senders"][0]
        assert card["daily_cap"] == 20
        assert card["warmup_allowance"] == 20
        assert card["sent_today"] == 7

    async def test_yesterdays_letters_do_not_count_today(
        self,
        client: AsyncClient,
        admin_token: str,
        sender: SenderModel,
        session: AsyncSession,
    ) -> None:
        """Вчерашняя отправка не съедает сегодняшний лимит."""
        await _sent_letters(session, sender, count=3, when=NOW - timedelta(days=1))

        response = await client.get("/api/senders", headers=bearer(admin_token))

        assert response.json()["senders"][0]["sent_today"] == 0

    async def test_enabling_restarts_the_warmup(
        self, client: AsyncClient, admin_token: str, sender: SenderModel
    ) -> None:
        await client.post(
            f"/api/senders/{sender.id}/disable",
            json={"reason": "проверка"},
            headers=bearer(admin_token),
        )

        response = await client.post(
            f"/api/senders/{sender.id}/enable", headers=bearer(admin_token)
        )

        card = response.json()
        assert card["enabled"] is True
        assert card["warmup_day"] == 1
        assert card["warmup_allowance"] < card["daily_cap"]

    async def test_disabling_keeps_the_reason(
        self, client: AsyncClient, admin_token: str, sender: SenderModel
    ) -> None:
        response = await client.post(
            f"/api/senders/{sender.id}/disable",
            json={"reason": "доля отказов 7%"},
            headers=bearer(admin_token),
        )

        assert response.json()["pause_reason"] == "доля отказов 7%"

    async def test_unknown_sender_is_not_found(self, client: AsyncClient, admin_token: str) -> None:
        response = await client.post("/api/senders/9999/enable", headers=bearer(admin_token))
        assert response.status_code == 404


class TestThreads:
    async def test_state_is_computed_not_stored(
        self, client: AsyncClient, operator_token: str, thread: ThreadModel
    ) -> None:
        """В базе у диалога `status = open`, а на экране «цена получена»:
        состояние считается по событиям."""
        assert thread.status.value == "open"

        response = await client.get("/api/threads", headers=bearer(operator_token))

        row = response.json()[0]
        assert row["state"] == "priced"
        assert row["price_white"] == "250.00"

    async def test_list_is_every_thread_not_the_newest_two_hundred(
        self,
        client: AsyncClient,
        operator_token: str,
        thread: ThreadModel,
        session: AsyncSession,
    ) -> None:
        """Диалог, заведённый первым, — в списке и при двухстах более новых: с двести
        первого он выпадал, хотя главная его считала (аудит 09.10.2026)."""
        session.add_all(
            ThreadModel(domain_id=thread.domain_id, campaign_id=thread.campaign_id)
            for _ in range(200)
        )
        await session.commit()

        response = await client.get("/api/threads", headers=bearer(operator_token))

        ids = [row["id"] for row in response.json()]
        assert len(ids) == 201
        assert ids[-1] == thread.id

    async def test_conversation_keeps_the_original_text(
        self, client: AsyncClient, operator_token: str, thread: ThreadModel
    ) -> None:
        """Распознанное отдаётся рядом с исходным текстом, а не вместо:
        иначе спорный разбор нечем проверить."""
        response = await client.get(f"/api/threads/{thread.id}", headers=bearer(operator_token))

        body = response.json()
        assert body["letters"][0]["subject"] == "Стоимость размещения"
        assert "250 EUR" in body["incoming"][0]["raw_body"]
        assert body["incoming"][0]["price_white"] == "250.00"

    async def test_reply_card_gives_what_the_person_wrote_apart_from_the_quote(
        self,
        client: AsyncClient,
        operator_token: str,
        thread: ThreadModel,
        session: AsyncSession,
    ) -> None:
        """Свежая часть ответа — отдельно от цитаты нашего письма и подписи: экран
        показывает её, а письмо целиком — по раскрытию. Отрезать нечего — весь текст."""
        reply = (await session.execute(select(ReplyModel))).scalars().one()
        plain = await client.get(f"/api/threads/{thread.id}", headers=bearer(operator_token))
        reply.raw_body = (
            "Guest post is 250 EUR.\n\nBest,\nAnna\n\n"
            "On Thu, Oct 8, 2026 at 3:09 PM Alex <alex@mail.example.test> wrote:\n"
            "> Hello, what is the fee per article?\n"
        )
        await session.commit()

        quoted = await client.get(f"/api/threads/{thread.id}", headers=bearer(operator_token))

        card = quoted.json()["incoming"][0]
        assert card["fresh_body"] == "Guest post is 250 EUR.\n\nBest,\nAnna"
        assert "what is the fee" in card["raw_body"]
        first = plain.json()["incoming"][0]
        assert first["fresh_body"] == first["raw_body"].strip()

    async def test_reply_card_lists_every_named_price(
        self,
        client: AsyncClient,
        operator_token: str,
        thread: ThreadModel,
        session: AsyncSession,
    ) -> None:
        """Цены списком — рядом с главной ценой; разобранный до списка ответ
        отдаёт пусто, а не «цен нет»: это разные ответы."""
        reply = (await session.execute(select(ReplyModel))).scalars().one()
        before = await client.get(f"/api/threads/{thread.id}", headers=bearer(operator_token))
        reply.offers = [
            {
                "product": "homepage link",
                "niche": "casino",
                "price": "500.00",
                "currency": "EUR",
                "period": "month",
            }
        ]
        await session.commit()

        response = await client.get(f"/api/threads/{thread.id}", headers=bearer(operator_token))

        assert before.json()["incoming"][0]["offers"] is None
        assert response.json()["incoming"][0]["offers"] == [
            {
                "product": "homepage link",
                "niche": "casino",
                "price": "500.00",
                "currency": "EUR",
                "period": "month",
            }
        ]

    async def test_letter_share_and_corridor_come_from_the_server(
        self,
        client: AsyncClient,
        operator_token: str,
        thread: ThreadModel,
        session: AsyncSession,
    ) -> None:
        """Отличие письма — долей, как у письма в очереди, а коридор — с сервера.

        Поле в базе называется `uniqueness_pct`, но хранит долю; карточка
        отдавала его под этим именем, экран поверил имени и печатал «0%»
        у письма с отличием 19%, а рядом — вшитое «цель 15–25%».
        """
        letter = (await session.execute(select(MessageModel))).scalars().one()
        letter.uniqueness_pct = 0.19
        await session.commit()

        response = await client.get(f"/api/threads/{thread.id}", headers=bearer(operator_token))

        body = response.json()
        assert body["letters"][0]["uniqueness"] == 0.19
        assert "uniqueness_pct" not in body["letters"][0]
        assert body["corridor"] == {
            "min": cfg.UNIQUENESS_TARGET_MIN,
            "max": cfg.UNIQUENESS_TARGET_MAX,
        }

    async def test_card_names_the_thread_box_and_the_next_followup(
        self,
        client: AsyncClient,
        operator_token: str,
        thread: ThreadModel,
        sender: SenderModel,
        session: AsyncSession,
    ) -> None:
        """Ящик переписки и срок добивки — в карточке: добивка, которая ждёт
        ящик на паузе, говорит почему, а не молчит до клика «Ответить»."""
        due = NOW + timedelta(days=2)
        letter = (await session.execute(select(MessageModel))).scalars().one()
        letter.sender_id = sender.id
        letter.next_action_at = due
        sender.status = SenderStatus.PAUSED
        sender.pause_reason = "доля отказов 7%"
        await session.commit()

        response = await client.get(f"/api/threads/{thread.id}", headers=bearer(operator_token))

        mail = response.json()["mail"]
        assert (mail["mailbox"], mail["next_step"]) == (sender.email, 1)
        assert datetime.fromisoformat(mail["next_at"]) == due
        assert mail["waiting"].startswith(
            f"Ящик {sender.email} сейчас не пишет (на паузе: доля отказов 7%)"
        )

    async def test_unknown_thread_is_not_found(
        self, client: AsyncClient, operator_token: str
    ) -> None:
        response = await client.get("/api/threads/9999", headers=bearer(operator_token))
        assert response.status_code == 404
