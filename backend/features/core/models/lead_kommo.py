"""Лид рекламодателя в Kommo: сделка через шлюз агентства — одна на переписку.

Строка заводится, когда лид взят в работу (`lead_kommo/handoff.py`): с ней задача очереди знает, что
записывать, а повтор — что сделка уже есть. Без неё второе «взять в работу» в той же переписке или
повтор задачи завели бы вторую сделку: защиты от дублей у шлюза нет.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import BigInteger, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import DateTime

from backend.features.core.models._mixins import ReplyRowMixin, TimestampedMixin
from backend.shared.database.base import Base


class LeadKommoModel(TimestampedMixin, ReplyRowMixin, Base):
    """Что с записью лида в Kommo.

    Состояние (`lead_kommo/handoff.State`): `pending` — ждёт задачи; `retry` — шлюз не ответил,
    проход повторит; `unconfirmed` — запрос ушёл, ответ потерян: сделка могла создаться, повтора нет,
    проверяет человек; `failed` — шлюз отказал (ключ, форма) — повтор не поможет; `done` — сделка
    есть (`kommo_lead_id`). Kommo для лидов не подключён (тег не задан) — строки нет вовсе.

    Ответ — тот, что взяли в работу (`ReplyRowMixin`); переписка — ключ: сделка одна на переписку.
    """

    __tablename__ = "lead_kommo"

    id: Mapped[int] = mapped_column(primary_key=True)
    state: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    #: Номер сделки в Kommo — пишется сразу после ответа шлюза: потерять его значит завести вторую.
    kommo_lead_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    #: Сколько раз задача ходила в шлюз.
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    #: Последний отказ шлюза словами — без ключа и адреса.
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: Когда проходу браться за строку (ждёт задачи или повтора); пусто — браться не за что.
    due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: Задача взяла строку: вторая ждёт, пока захват не устареет.
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: Кто передал: почта человека, нажавшего «взять в работу», или «модель» у автопередачи.
    started_by: Mapped[str] = mapped_column(String(128), nullable=False)
    #: Когда сделка заведена.
    done_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        UniqueConstraint("thread_id", name="uq_lead_kommo_thread"),
        # Проход берёт строки по состоянию, чей срок наступил.
        Index("idx_lead_kommo_state_due", "state", "due_at"),
    )
