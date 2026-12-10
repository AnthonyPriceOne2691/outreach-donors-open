"""Выдача через Ahrefs `serp-overview`.

Это запасной и отладочный источник, не основной. Замер (okf/unit-economy.md):
при равном результате ключевое слово здесь в разы дороже, чем у DataForSEO,
а тратит тот ресурс, которого у нас мало.

Зачем он всё-таки есть: отладка не требует чужого аккаунта и баланса,
а прогон переживёт падение основного провайдера. Десяток ключей на проверку
логики обходится в приемлемое число юнитов.

Поля метрик в запрос НЕ включаются намеренно: с ними тот же запрос в разы
дороже, а DR и трафик мы всё равно берём пакетом из batch-analysis, где
домен стоит намного дешевле. Сам запрос
собирает клиент Ahrefs — знание об эндпоинтах провайдера живёт там, а не
размазано по адаптерам.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from backend.features.ahrefs.client import AhrefsClient
from backend.features.serp.protocol import (
    SerpAnswer,
    SerpPages,
    SerpProgress,
    SerpResult,
    SerpWatch,
    distinct_keywords,
)


class AhrefsSerpProvider:
    """Источник выдачи поверх клиента Ahrefs."""

    name = "ahrefs"

    #: Деньгами этот источник не платит: его расход — юниты, и они едут
    #: в журнал копилкой клиента Ahrefs. Ноль здесь — не «бесплатно»,
    #: а «не в этой валюте».
    spent = 0.0

    def __init__(self, client: AhrefsClient) -> None:
        self._client = client

    async def search(
        self,
        keywords: Sequence[str],
        country: str,
        *,
        depth_pages: int = 1,
        start_page: int = 1,
        watch: SerpWatch | None = None,
    ) -> SerpAnswer:
        """Выдача по пачке ключей, по вызову на ключ.

        **Смещения у Ahrefs нет, и отказа из-за этого нет.** Вызов один и тот же при любой
        глубине: глубину режем мы, а не запрос, и платим за ключ, а не за страницу.
        Страницы `start_page..depth_pages` — тот же ответ без первых позиций: смысл
        протокола тот же, позиции Ahrefs и так сквозные. Экономии смещения здесь нет,
        но нет и переплаты против покупки без смещения. Отказ оставил бы прогон без
        запасного источника ровно тогда, когда упал основной.
        """
        pages = SerpPages(first=start_page, last=depth_pages)

        date = datetime.now(UTC).date().isoformat()
        wanted = pages.skipped + pages.results

        # У этого провайдера запрос синхронный и быстрый, поэтому пачка
        # раскладывается в последовательные вызовы. Ограничитель частоты
        # в клиенте не даёт превысить лимит Ahrefs. Повтор ключа — один
        # вызов: каждый стоит юнитов (правило — `protocol.distinct_keywords`).
        out: dict[str, list[SerpResult]] = {}
        unique = distinct_keywords(keywords)
        watch = watch or SerpWatch()
        await watch.progress(SerpProgress(done=0, total=len(unique)))
        for done, keyword in enumerate(unique, start=1):
            response = await self._client.serp_overview(keyword, country, date)
            out[keyword] = _take_organic(response.rows, wanted)[pages.skipped :]
            await watch.progress(SerpProgress(done=done, total=len(unique), keyword=keyword))
        return out


def _take_organic(rows: list[dict[str, Any]], wanted: int) -> list[SerpResult]:
    """Органические позиции из ответа.

    Строки без адреса пропускаются: Ahrefs отдаёт в выдаче и блоки вроде
    «люди также спрашивают», а это не доноры.
    """
    results: list[SerpResult] = []
    for row in rows:
        url = row.get("url")
        position = row.get("position")
        if not isinstance(url, str) or not isinstance(position, int):
            continue
        results.append(SerpResult(position=position, url=url))
        if len(results) >= wanted:
            break
    return results
