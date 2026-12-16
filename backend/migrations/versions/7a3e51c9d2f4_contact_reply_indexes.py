"""письма и ответы: индексы по адресу получателя и по письму ответа — экраны «Письма» и меню

Revision ID: 7a3e51c9d2f4
Revises: 4c1d0a7e9b35
Create Date: 2026-12-16 13:00:00.000000

Вкладка «Письма» рекламодателей снова открывалась слишком долго (15.12.2026), главная и счётчики
меню — с задержкой: воронка спрашивает письма каждого адреса и ответы на каждое письмо, а индексов
по `messages.contact_id` и `replies.message_id` не было — план читал обе таблицы целиком на каждую
строку. Третья причина — правило «кому не пишем» по имени домена — снята в запросе
(`runs/exclusions.named`), индекса ей не нужно.

**Где индексы уже стоят, ревизия их не трогает** (`IF NOT EXISTS`): на боевой базе их построили
заранее, без блокировки записи. **Замок — с пределом ожидания** (`SET LOCAL lock_timeout`), как у
`b112b69c36cb`: письма и ответы пишут воркеры, и за долгой транзакцией выкатка встала бы вместе с
ними — с пределом она падает словами через пять секунд, повторить.

Откат снимает оба индекса.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "7a3e51c9d2f4"  # pragma: allowlist secret
down_revision: str | Sequence[str] | None = "4c1d0a7e9b35"  # pragma: allowlist secret
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

LOCK_TIMEOUT = "SET LOCAL lock_timeout = '5s'"
INDEXES = (
    ("idx_messages_contact_id", "messages", "contact_id"),
    ("idx_replies_message_id", "replies", "message_id"),
)


def upgrade() -> None:
    op.execute(LOCK_TIMEOUT)
    for name, table, column in INDEXES:
        op.create_index(name, table, [column], unique=False, if_not_exists=True)


def downgrade() -> None:
    op.execute(LOCK_TIMEOUT)
    for name, table, _column in INDEXES:
        op.drop_index(name, table_name=table, if_exists=True)
