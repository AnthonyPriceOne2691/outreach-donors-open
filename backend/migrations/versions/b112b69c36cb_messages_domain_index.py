"""письма: индекс по домену — воронка рекламодателей на вкладке «Письма»

Revision ID: b112b69c36cb
Revises: 2e2c304e1a1c
Create Date: 2026-12-01 12:30:00.000000

Вкладка «Письма» рекламодателей открывалась слишком долго (01.12.2026):
последний шаг воронки отбора (`letters/recipients._last_steps` — «ещё не писали», «следующий
адрес», «адреса кончились») спрашивает письма каждого домена вложенными проверками, а индекса
писем по домену не было — план читал таблицу писем целиком на каждый из доменов
рекламодателей. Индекс `idx_messages_domain_id` превращает каждый такой просмотр в поиск по
индексу. Индекс на таблице писем строится быстро. **Замок — с
пределом ожидания** (`SET LOCAL lock_timeout`), как у `2e2c304e1a1c`: письма пишут воркеры, и за
долгой транзакцией выкатка встала бы вместе с ними — с пределом она падает словами через пять
секунд, повторить.

Откат снимает индекс.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "b112b69c36cb"  # pragma: allowlist secret
down_revision: str | Sequence[str] | None = "2e2c304e1a1c"  # pragma: allowlist secret
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

LOCK_TIMEOUT = "SET LOCAL lock_timeout = '5s'"
INDEX = "idx_messages_domain_id"


def upgrade() -> None:
    op.execute(LOCK_TIMEOUT)
    op.create_index(INDEX, "messages", ["domain_id"], unique=False)


def downgrade() -> None:
    op.execute(LOCK_TIMEOUT)
    op.drop_index(INDEX, table_name="messages")
