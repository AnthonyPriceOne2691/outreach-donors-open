"""расход: резерв вызова модели и оценка — состояние строки, метка вызова и срок резерва

Revision ID: 2e2c304e1a1c
Revises: 1c887af8d105
Create Date: 2026-11-29 01:00:00.000000

Вызов модели теперь как авторизация платежа (`shared/llm_spend.py`, 28.11.2026): до вызова —
строка-резерв худшего случая, после — расчёт. У строки расхода появляется:

- `state` — чья это цифра: `fact` (счёт провайдера, как все строки до ревизии), `reserved`
  (резерв вызова «в пути»), `estimated` (резерв, оставленный оценкой: провайдер мог взять деньги,
  а счёта нет). Потолки считают все три — сумма строк, остаток полем по-прежнему не хранится;
- `call_id` — метка вызова, ушедшая провайдеру (`X-Client-Request-Id`);
- `deadline` — срок резерва: позже незакрытый резерв сторож переводит в оценку
  (`core/usage_holds.expire`), и частичный индекс по нему — только среди резервов.

Колонки с постоянным умолчанием или пустые — Postgres добавляет их без перезаписи таблицы;
проверка состояния смотрит строки один раз (у всех прежних — `fact`). **Замок — с пределом
ожидания** (`SET LOCAL lock_timeout`), как у `1c887af8d105`: строки расхода пишут все процессы,
и за долгой транзакцией выкатка встала бы вместе с ними. С пределом выкатка падает словами через
пять секунд — повторить.

Откат снимает колонки, проверку и индекс; резервы и оценки остаются строками расхода без пометки.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "2e2c304e1a1c"  # pragma: allowlist secret
down_revision: str | Sequence[str] | None = "1c887af8d105"  # pragma: allowlist secret
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

LOCK_TIMEOUT = "SET LOCAL lock_timeout = '5s'"
TABLE = "usage_records"


def upgrade() -> None:
    """Состояние строки расхода, метка вызова и срок резерва."""
    op.execute(LOCK_TIMEOUT)
    op.add_column(
        TABLE, sa.Column("state", sa.String(length=16), nullable=False, server_default="fact")
    )
    op.add_column(TABLE, sa.Column("call_id", sa.String(length=64), nullable=True))
    op.add_column(TABLE, sa.Column("deadline", sa.DateTime(timezone=True), nullable=True))
    op.create_check_constraint(
        "ck_usage_state", TABLE, "state IN ('fact', 'reserved', 'estimated')"
    )
    op.create_index(
        "idx_usage_reserved_deadline",
        TABLE,
        ["deadline"],
        postgresql_where=sa.text("state = 'reserved'"),
    )


def downgrade() -> None:
    """Снять состояние, метку и срок."""
    op.execute(LOCK_TIMEOUT)
    op.drop_index("idx_usage_reserved_deadline", table_name=TABLE)
    op.drop_constraint("ck_usage_state", TABLE, type_="check")
    op.drop_column(TABLE, "deadline")
    op.drop_column(TABLE, "call_id")
    op.drop_column(TABLE, "state")
