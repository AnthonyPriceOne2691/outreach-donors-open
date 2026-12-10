"""лид рекламодателя в Kommo: сделка через шлюз агентства — одна на переписку

Revision ID: 4c1d0a7e9b35
Revises: 35fe212c7c8b
Create Date: 2026-12-07 12:00:00.000000

Лид, взятый в работу, уходит сделкой в Kommo тем же шлюзом, что лиды продаж (`lead_kommo/handoff.py`).

- `lead_kommo` — строка на переписку: ответ, который взяли в работу, состояние записи, номер сделки,
  попытки, последний отказ, срок прохода, захват задачи, кто передал и когда сделка заведена.
  Переписка — ключ (`uq_lead_kommo_thread`): сделка одна на переписку, второе «взять в работу» и повтор
  задачи второй не заведут. Проход ищет строки по состоянию и сроку (`idx_lead_kommo_state_due`).

Таблица новая и пустая, но её внешние ключи на время создания берут замок на ответы и переписки —
**замок с пределом ожидания** (`SET LOCAL lock_timeout`), как у `35fe212c7c8b`.

Откат снимает таблицу. Сделки в Kommo остаются там — их номера уходят вместе со строками, поэтому
откат после первых передач — только словом владельца.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "4c1d0a7e9b35"  # pragma: allowlist secret
down_revision: str | Sequence[str] | None = "35fe212c7c8b"  # pragma: allowlist secret
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

LOCK_TIMEOUT = "SET LOCAL lock_timeout = '5s'"
TABLE = "lead_kommo"
STATE_DUE = "idx_lead_kommo_state_due"
#: Время с поясом — у срока и у всех меток строки.
MOMENT = sa.DateTime(timezone=True)


def _gone_with(column: str, target: str, *, unique: bool = False) -> sa.Column:
    """Обязательная ссылка, с которой строка и уходит: удалили ответ или переписку — нет и строки."""
    return sa.Column(
        column,
        sa.Integer(),
        sa.ForeignKey(f"{target}.id", ondelete="CASCADE"),
        nullable=False,
        unique=unique,
    )


def upgrade() -> None:
    """Таблица лидов в Kommo: ключ «одна сделка на переписку» и индекс прохода."""
    op.execute(LOCK_TIMEOUT)
    op.create_table(
        TABLE,
        sa.Column("id", sa.Integer(), primary_key=True),
        # На ответ — одна строка; на переписку — тоже одна (ключ ниже).
        _gone_with("reply_id", "replies", unique=True),
        _gone_with("thread_id", "threads"),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("kommo_lead_id", sa.BigInteger()),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_error", sa.Text()),
        sa.Column("due_at", MOMENT),
        sa.Column("claimed_at", MOMENT),
        sa.Column("started_by", sa.String(128), nullable=False),
        sa.Column("done_at", MOMENT),
        # Метки строки — как у `TimestampedMixin`: обязательные, с минутой записи.
        *(
            sa.Column(name, MOMENT, nullable=False, server_default=sa.func.now())
            for name in ("created_at", "updated_at")
        ),
        sa.UniqueConstraint("thread_id", name="uq_lead_kommo_thread"),
    )
    op.create_index(STATE_DUE, TABLE, ["state", "due_at"])


def downgrade() -> None:
    """Таблица снимается; сделки в Kommo остаются."""
    op.execute(LOCK_TIMEOUT)
    op.drop_index(STATE_DUE, table_name=TABLE)
    op.drop_table(TABLE)
