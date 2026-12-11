"""Решал ли в диалоге человек (`replies/lead_decision.py`, 02.12.2026).

Парковка лида моделью — ему пишет система, уточнение или напоминание по таймеру, — ставит те же
«кто и когда», что решение человека, но решением не считается. Отказ модели и любое решение человека —
считаются, как и до парковки. Проверяется запрос (`decided`) рядом с тем же правилом в коде
(`is_parked`), и пустые поля решения: сравнение с NULL в SQL — «неизвестно», и без `coalesce` ответ с
пустым словом решения выпал бы из «решённых».
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from backend.features.core.domain import ReplyKind
from backend.features.core.models.outreach import ReplyModel
from backend.features.replies import lead_decision
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

NOW = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)
HUMAN = "анна@site-sample.com"
MODEL = lead_decision.MODEL_BY


@pytest.mark.parametrize(
    ("by", "at", "decision", "decided"),
    [
        (None, None, None, False),  # ждёт человека
        (HUMAN, NOW, None, True),  # взят в работу
        (HUMAN, NOW, "refused", True),  # отказ человека
        (MODEL, NOW, "refused", True),  # отказ модели — решение, как и было
        (MODEL, NOW, "clarified", False),  # лиду пишет система: уточнение
        (MODEL, NOW, "timer", False),  # лид на таймере
        (None, NOW, None, True),  # «когда» без «кто» — решение, а не NULL
        (MODEL, NOW, None, True),  # модель без слова парковки — не парковка
    ],
)
async def test_decided_leaves_out_only_our_parking(
    session: AsyncSession, by: str | None, at: datetime | None, decision: str | None, decided: bool
) -> None:
    reply = ReplyModel(
        kind=ReplyKind.HUMAN, raw_body="Hello.", reviewed_by=by, reviewed_at=at, decision=decision
    )
    session.add(reply)
    await session.flush()

    found = await session.scalar(
        select(ReplyModel.id).where(ReplyModel.id == reply.id, lead_decision.decided())
    )
    parked = await session.scalar(
        select(ReplyModel.id).where(ReplyModel.id == reply.id, lead_decision.parked())
    )

    assert (found is not None) is decided
    assert (parked is not None) is lead_decision.is_parked(reply)
    assert lead_decision.is_parked(reply) is (at is not None and not decided)


def test_the_words_name_who_decided_and_how() -> None:
    """Слова отказа «взять» и «в отказ» (`ReplyRepository.open_lead`): парковка — своими словами."""
    assert lead_decision.done(None) == "в работе: взял"
    assert lead_decision.done("refused") == "в отказе: отказал"
    assert lead_decision.done("clarified") == "ждёт ответа на уточнение: решила"
    assert lead_decision.done("timer") == "на таймере: решила"
    assert lead_decision.done("unknown") == "в работе: взял"
