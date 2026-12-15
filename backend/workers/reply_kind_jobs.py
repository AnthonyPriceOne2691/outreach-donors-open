"""Проход вида ответа рекламодателя — проводка (`replies/reply_kind_pass.py`).

Идёт в процессе разбора (`workers/reaper.py`) своим циклом. Своя у прохода только проводка: база,
клиент модели и рубильник (`OUTREACH_ADVERTISER_REPLY_KIND`). Сначала — отказы, которые удержала
переадресация, а она решилась (`reply_kind_pass.settle`): по снимку, модель не нужна. Ждущих ответов
нет — клиент модели проход не собирает.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.config import reply_kind as reply_kind_cfg
from backend.config import storage
from backend.features.replies import reply_kind_pass
from backend.features.replies.advertiser_reply import ReplyKindClient

logger = logging.getLogger(__name__)


async def run_pass() -> None:
    """Один проход: ждущие человека ответы людей рекламодателям — модели."""
    if not reply_kind_cfg.ENABLED:
        return
    engine = create_async_engine(storage.DSN)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with factory() as session:
            settled = await reply_kind_pass.settle(
                session, now=datetime.now(UTC), limit=reply_kind_cfg.BATCH
            )
            if settled:
                logger.info("вид ответа: после переадресации в отказ по снимку %s", settled)
            if not await session.scalar(select(exists(reply_kind_pass.waiting().subquery()))):
                return
        client = ReplyKindClient()
        try:
            async with factory() as session:
                passed = await reply_kind_pass.run(
                    session, client, now=datetime.now(UTC), limit=reply_kind_cfg.BATCH
                )
        finally:
            await client.aclose()
        logger.info(
            "вид ответа: прочитано %s, пустых %s, в отказ %s, отказ не поставлен %s, "
            "припарковано %s, в Kommo без человека %s, спросить снова %s",
            passed.read,
            passed.empty,
            passed.refused,
            passed.held,
            passed.parked,
            passed.handed,
            passed.retry,
            extra={"stopped": passed.stopped},
        )
    finally:
        await engine.dispose()
