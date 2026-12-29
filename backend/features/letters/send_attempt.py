"""Захват письма перед отправкой и возврат после явного отказа почты.

Каждый переход фиксируется отдельно. При неизвестном исходе вызова почты
письмо остаётся в состоянии «отправляется» до выяснения результата.
"""

from __future__ import annotations

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from backend.features.core.domain import MessageStatus
from backend.features.core.models.outreach import MessageModel
from backend.features.letters.send_refusals import NotQueuedError


async def claim(
    session: AsyncSession,
    message: MessageModel,
    sender_id: int,
    internet_message_id: str,
) -> None:
    """Захватить письмо, пока оно в очереди, и записать Message-ID до вызова почты.

    Статус при чтении мог устареть. Условие проверяет база в том же UPDATE,
    поэтому из двух одновременных запросов письмо захватит только один.
    """
    claimed = await session.execute(
        update(MessageModel)
        .where(
            MessageModel.id == message.id,
            MessageModel.status == MessageStatus.QUEUED,
        )
        .values(
            status=MessageStatus.SENDING,
            sender_id=sender_id,
            internet_message_id=internet_message_id,
        )
        .returning(MessageModel.id)
        # Обновляем и прочитанный объект. Иначе при отказе почты сессия
        # может счесть возврат к прежним значениям отсутствием изменений.
        .execution_options(synchronize_session="fetch")
    )
    if claimed.first() is None:
        raise NotQueuedError(
            f"Письмо №{message.id} уже не в очереди: его секундой раньше "
            "взяла другая отправка. Второе письмо тому же донору не уходит — "
            "чем кончилась первая, видно в очереди писем"
        )
    await session.commit()


async def requeue(
    session: AsyncSession,
    message: MessageModel,
    before: tuple[int | None, str | None],
    internet_message_id: str,
) -> None:
    """Вернуть в очередь только попытку, которой отказала почта.

    Пока ждали отказа, событие могло подтвердить отправку или письмо могла
    захватить другая попытка. Её отличает новый Message-ID даже при том же
    ящике. Прежние реквизиты нужны для запоздалого события платформы.
    """
    returned = await session.execute(
        update(MessageModel)
        .where(
            MessageModel.id == message.id,
            MessageModel.status == MessageStatus.SENDING,
            MessageModel.internet_message_id == internet_message_id,
        )
        .values(
            status=MessageStatus.QUEUED,
            sender_id=before[0],
            internet_message_id=before[1],
        )
        .returning(MessageModel.id)
        .execution_options(synchronize_session="fetch")
    )
    if returned.first() is None:
        await session.refresh(message)
    await session.commit()
