"""Ежедневная проверка доменов рассылки в DBL."""

from __future__ import annotations

import logging
from datetime import UTC, datetime

import dns.asyncresolver
import dns.resolver
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.config import storage
from backend.features.outreach import domain_day
from backend.shared.queue import connection

logger = logging.getLogger(__name__)

DBL_ZONE = "dbl.spamhaus.org."
DBL_LISTED = frozenset(f"127.0.1.{code}" for code in (2, 4, 5, 6, 102, 103, 104, 105, 106))


async def listed_domains(domains: tuple[str, ...]) -> list[str]:
    """Проверить полные имена в DBL. Служебный ответ и сбой DNS оставляют проход неуспешным."""
    listed: list[str] = []
    for domain in domains:
        try:
            answer = await dns.asyncresolver.resolve(f"{domain}.{DBL_ZONE}", "A", lifetime=5.0)
        except dns.resolver.NXDOMAIN:
            logger.debug("DBL вернул NXDOMAIN, домен отсутствует в списке")
            continue
        codes = {str(record) for record in answer}
        if not codes or not codes <= DBL_LISTED:
            raise domain_day.DayError("Источник DBL не подтвердил результат проверки")
        listed.append(domain)
    return listed


async def check_domains() -> None:
    """Проверить домены за московский день, освободив соединение с базой до опроса DNS."""
    engine = create_async_engine(storage.DSN)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with factory() as session:

            async def check(domains: tuple[str, ...]) -> list[str]:
                await session.rollback()
                return await listed_domains(domains)

            with connection() as redis:
                moment = datetime.now(UTC)
                try:
                    report = await domain_day.run_once(session, check, redis=redis, now=moment)
                except dns.resolver.LifetimeTimeout:
                    logger.warning(
                        "Домены рассылки за %s — не проверено (DNS не ответил вовремя)",
                        domain_day.moscow_day(moment),
                    )
                    return
    finally:
        await engine.dispose()
    if report.state != "done":
        logger.warning(
            "Домены рассылки за %s — не проверено (%s)", report.day, report.error or report.state
        )
    elif not report.repeated:
        logger.info(
            "Проверка доменов за %s завершена, проверено %d, в DBL %d",
            report.day,
            len(report.domains),
            len(report.listed or ()),
        )
