"""Письмо лиду рекламодателя без человека: уточнение предложения, таймер «свяжемся позже» или
переспрос пустого ответа.

Строка — на ответ, по которому лид припаркован (`replies/lead_park.py`): вместо «ждёт человека»
система сама пишет неизменяемое письмо в ту же переписку. В строке всё, что решено, и почему: без
неё повторный проход завёл бы второе письмо, а экран не знал бы, что лид на таймере и до какого дня.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import ForeignKey, Index, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import DateTime

from backend.features.core.models._mixins import ReplyRowMixin, TimestampedMixin
from backend.shared.database.base import Base


class LeadLetterModel(TimestampedMixin, ReplyRowMixin, Base):
    """Письмо лиду по одному ответу: какое, к какому сроку — и что с ним стало.

    Вид (`replies/lead_park.Kind`): `clarify` — уточнение предложения, `timer` — таймер с одним
    напоминанием, `empty` — переспрос пустого ответа (10.12.2026). Состояние
    (`replies/lead_park.State`): `pending` — ждёт срока, письма нет; `letter` — письмо заведено
    (`message_id`) и ждёт отправки; `sent` — ушло (таймер после этого ждёт ответа ещё срок);
    `expired` — таймер: и на напоминание ответа нет; `cancelled` — снято (`reason` — почему
    словами); `stopped` — письмо не ушло или не дошло.

    Ответ и переписка — `ReplyRowMixin`: на ответ одна строка, и уходит она вместе с ним. Одно
    уточнение и один таймер на переписку (`thread_id` + `kind`): второго уточнения нет, снятый
    таймер заново не ставится.
    """

    __tablename__ = "lead_letters"

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    #: Когда проходу браться за строку: у уточнения — сразу; у таймера — срок после ответа, а
    #: после напоминания — срок после него, когда лид снова ждёт человека.
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    message_id: Mapped[int | None] = mapped_column(
        ForeignKey("messages.id", ondelete="SET NULL"), nullable=True
    )
    #: Почему снято или чего письмо ждёт сейчас — словами для экрана.
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: Когда проход в последний раз брался за строку: сбой отправки ждёт паузу.
    tried_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: Когда строка пришла к концу: уточнение ушло, таймер истёк, снято или остановлено.
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        # Ключ «одно письмо вида на переписку» — он же индекс по переписке: `thread_id` в нём
        # первым, и поиск строк переписки, и каскад удаления идут по нему без отдельного индекса.
        UniqueConstraint("thread_id", "kind", name="uq_lead_letters_thread_kind"),
        # Проход берёт строки по состоянию, чей срок наступил.
        Index("idx_lead_letters_state_due", "state", "due_at"),
    )
