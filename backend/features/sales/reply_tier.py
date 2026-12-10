"""Тариф вызова вида ответа продаж (01.12.2026): обычный в работе, экономный Flex той же модели — по константе.

Вердикты Flex той же модели не во всём совпадают с обычным тарифом: заинтересованный лид может
уйти в «не сейчас» (диалог закрывается). Решение владельца 01.12: в работе — обычный тариф
(`TIER`); Flex готов и включается одной константой. Вид ответа идёт задачей очереди: минута
ожидания ему ничего не стоит, а у Flex — половина цены (`segment_tier.FLEX_PRICE_SHARE`).

Повторы 429 и пауза — как у судьи сбора базы (`segment_tier.FlexPass`). Разбор не встаёт: Flex занят и после
повторов, до провайдера не дошли или ответ не пришёл за срок клиента (`LLM_TIMEOUT_S`) — тот же запрос
обычным тарифом. Нет кредитов, ключ не принят, ответ не разобран — отказ как есть: обычный тариф его не
исправит. Откат — строкой в журнал: по ней видно, сколько вызовов шло по полной цене.

Ответ потерян (`LOST`) после возможной доставки: `post_chat` оставил резерв Flex оценкой — вызов мог быть
оплачен; обычный вызов следом пишет свою строку. Это редкость и цена надёжности: ответ лида без вида ждал бы
человека.
"""

from __future__ import annotations

import logging
from typing import Any

import httpx

from backend.features.sales.segment_tier import FlexPass, JudgeTier, busy, tier_fields
from backend.shared.llm import Refusal, post_chat
from backend.shared.llm_refusal import RefusalKind

logger = logging.getLogger(__name__)

#: Тариф вида ответа в работе — обычный (решение владельца 01.12). Тест и замер называют свой явно
#: (`KindClient(tier=…)`); Flex с откатом — `JudgeTier.FLEX`.
TIER = JudgeTier.STANDARD
#: Отказы экономного тарифа, после которых тот же запрос уходит обычным: до провайдера не дошли или
#: ответа нет в срок клиента. Занят и после повторов — `segment_tier.busy`.
FALLBACK = frozenset({RefusalKind.NETWORK, RefusalKind.LOST})


def falls_back(answer: dict[str, Any] | Refusal) -> bool:
    """Повторить ли запрос обычным тарифом: Flex занят и после повторов, сеть или ответ потерян."""
    return isinstance(answer, Refusal) and (busy(answer) or answer.kind in FALLBACK)


async def asked(
    http: httpx.AsyncClient,
    *,
    api_key: str,
    payload: dict[str, Any],
    tier: JudgeTier,
    topic: str,
    operation: str,
) -> dict[str, Any] | Refusal:
    """Вызов модели тарифом `tier`: обычный — `post_chat`, как был; Flex — повторы 429 и откат на обычный.
    `operation` — операция расхода вызывающего: ей пишется резерв модели (`llm.post_chat`)."""
    if tier is not JudgeTier.FLEX:
        return await post_chat(
            http, api_key=api_key, payload=payload, topic=topic, operation=operation
        )
    answer = await FlexPass().post(
        http,
        api_key=api_key,
        payload={**payload, **tier_fields(tier)},
        topic=topic,
        operation=operation,
    )
    if not falls_back(answer):
        return answer
    logger.warning(
        "%s: экономный тариф не ответил — тот же запрос обычным тарифом",
        topic,
        extra={"why": str(answer)},
    )
    return await post_chat(http, api_key=api_key, payload=payload, topic=topic, operation=operation)
