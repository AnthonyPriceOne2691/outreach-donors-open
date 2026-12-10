"""письма лиду рекламодателя без человека: уточнение предложения и таймер

Revision ID: 35fe212c7c8b
Revises: b112b69c36cb
Create Date: 2026-12-02 14:00:00.000000

Вид ответа рекламодателя (`replies/advertiser_reply.py`) называет, что человек ответил на первое
письмо. Два вида продолжаются без человека, неизменяемым письмом в ту же переписку: их прайс или
непонимание — уточнение предложения; «передали команде, вернёмся» — таймер с одним напоминанием
(`replies/lead_park.py`).

- `lead_letters` — строка на ответ, по которому лид припаркован: вид, состояние, срок, письмо, почему
  снято, когда проход брался за строку и когда она кончилась. Один ответ — одна строка (уникальный
  `reply_id`); одно уточнение и один таймер на переписку (уникальная пара `thread_id` + `kind`, она
  же индекс по переписке); проход ищет строки по состоянию и сроку (`idx_lead_letters_state_due`).
- `replies.decision` получает два слова — `clarified` и `timer` (`domain.ReplyDecision`): колонка —
  строка, ревизия её не трогает.

Таблица новая и пустая, но её внешние ключи на время создания берут замок на ответы, письма и
переписки — **замок с пределом ожидания** (`SET LOCAL lock_timeout`), как у `b112b69c36cb`: за
долгой транзакцией приёма выкатка встала бы вместе с вебхуком ответов, а с пределом падает словами
через пять секунд — повторить.

Откат снимает с лидов метки модели (`reviewed_by` — «модель», решение `clarified` или `timer`): без
таблицы их некому вести, и они снова ждут человека. Отказы модели и решения людей остаются. Затем
снимается таблица; письма, уже заведённые, остаются письмами переписки (шаги 400 и 500).
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "35fe212c7c8b"  # pragma: allowlist secret
down_revision: str | Sequence[str] | None = "b112b69c36cb"  # pragma: allowlist secret
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

LOCK_TIMEOUT = "SET LOCAL lock_timeout = '5s'"
TABLE = "lead_letters"
STATE_DUE = "idx_lead_letters_state_due"
#: Время с поясом — у срока и у всех меток строки.
MOMENT = sa.DateTime(timezone=True)
#: Метки модели снимаются только свои: кто — `lead_refusal.MODEL_BY`, слова — новые решения.
RELEASE = (
    "UPDATE replies SET decision = NULL, reviewed_by = NULL, reviewed_at = NULL "
    "WHERE reviewed_by = 'модель' AND decision IN ('clarified', 'timer')"
)


def upgrade() -> None:
    """Таблица писем лиду: ключ «одно письмо вида на переписку» и индекс прохода."""
    op.execute(LOCK_TIMEOUT)
    op.create_table(
        TABLE,
        sa.Column("id", sa.Integer(), primary_key=True),
        # Строка уходит с ответом и перепиской; на ответ — одна.
        sa.Column(
            "reply_id",
            sa.Integer(),
            sa.ForeignKey("replies.id", ondelete="CASCADE"),
            nullable=False,
            unique=True,
        ),
        sa.Column(
            "thread_id",
            sa.Integer(),
            sa.ForeignKey("threads.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("due_at", MOMENT, nullable=False),
        # Письмо удалили — строка остаётся без ссылки на него.
        sa.Column("message_id", sa.Integer(), sa.ForeignKey("messages.id", ondelete="SET NULL")),
        sa.Column("reason", sa.Text()),
        sa.Column("tried_at", MOMENT),
        sa.Column("decided_at", MOMENT),
        # Метки строки — как у `TimestampedMixin`: обязательные, с минутой записи.
        *(
            sa.Column(name, MOMENT, nullable=False, server_default=sa.func.now())
            for name in ("created_at", "updated_at")
        ),
        sa.UniqueConstraint("thread_id", "kind", name="uq_lead_letters_thread_kind"),
    )
    op.create_index(STATE_DUE, TABLE, ["state", "due_at"])


def downgrade() -> None:
    """Лиды с метками модели снова ждут человека; таблица снимается, письма остаются."""
    op.execute(LOCK_TIMEOUT)
    op.execute(RELEASE)
    op.drop_index(STATE_DUE, table_name=TABLE)
    op.drop_table(TABLE)
