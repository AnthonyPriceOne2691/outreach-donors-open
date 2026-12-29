"""Срез продаж по гипотезам с отдельной проверкой общих сделок.

Каждое событие входит по своему времени. Письма и ответы считаются отдельно
от передач, чтобы несколько ответов одного лида не умножали остальные числа.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime

from sqlalchemy import DateTime, Text, bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession

from backend.features.core.domain import GONE_STATUSES
from backend.features.letters.attempts import ANSWERS

CUTOFF = datetime(2026, 12, 22, 21, tzinfo=UTC)
NicheRow = tuple[int, int, int, int, int, int]

# В SQL подставляются только постоянные перечисления проекта. Граница и ящики
# передаются драйверу параметрами, включая пустой массив ящиков.
QUERY = text(
    """
    WITH limits AS (
        SELECT CAST(:cutoff AS timestamptz) AS until_at,
               CAST(:own_emails AS text[]) AS boxes
    ), eligible AS (
        SELECT l.id, l.hypothesis_id
        FROM sales_leads AS l CROSS JOIN limits AS p
        WHERE l.created_at < p.until_at
          AND NOT EXISTS (
              SELECT 1 FROM unnest(p.boxes) AS own(email)
              WHERE lower(trim(own.email)) = lower(trim(l.email))
          )
    ), first_letters AS (
        SELECT l.hypothesis_id, count(*) AS sent
        FROM eligible AS l
        JOIN sales_threads AS t ON t.lead_id = l.id
        JOIN messages AS m ON m.thread_id = t.thread_id
        CROSS JOIN limits AS p
        WHERE m.step = 0 AND m.answers_reply_id IS NULL
          AND m.status IN :gone
          AND coalesce(m.sent_at, m.created_at) < p.until_at
        GROUP BY l.hypothesis_id
    ), answered AS (
        SELECT l.hypothesis_id, count(DISTINCT l.id) AS people
        FROM eligible AS l
        JOIN sales_threads AS t ON t.lead_id = l.id
        JOIN replies AS r ON r.thread_id = t.thread_id
        CROSS JOIN limits AS p
        WHERE r.kind IN :answers AND r.created_at < p.until_at
        GROUP BY l.hypothesis_id
    ), transfers AS (
        SELECT l.hypothesis_id, h.id, h.kommo_lead_id
        FROM eligible AS l
        JOIN sales_handoffs AS h ON h.lead_id = l.id
        CROSS JOIN limits AS p
        WHERE h.created_at < p.until_at
    ), handed AS (
        SELECT hypothesis_id, count(*) AS total,
               count(DISTINCT kommo_lead_id) AS deals
        FROM transfers
        GROUP BY hypothesis_id
    ), shared_deals AS (
        SELECT kommo_lead_id
        FROM transfers
        WHERE kommo_lead_id IS NOT NULL
        GROUP BY kommo_lead_id
        HAVING count(*) > 1
    ), loaded AS (
        SELECT hypothesis_id, count(*) AS leads
        FROM eligible
        GROUP BY hypothesis_id
    )
    SELECT n.id AS hypothesis_id, coalesce(l.leads, 0) AS leads,
           coalesce(f.sent, 0) AS sent, coalesce(a.people, 0) AS answered,
           coalesce(h.total, 0) AS handed_off, coalesce(h.deals, 0) AS deals
    FROM sales_hypotheses AS n
    LEFT JOIN loaded AS l ON l.hypothesis_id = n.id
    LEFT JOIN first_letters AS f ON f.hypothesis_id = n.id
    LEFT JOIN answered AS a ON a.hypothesis_id = n.id
    LEFT JOIN handed AS h ON h.hypothesis_id = n.id
    UNION ALL
    SELECT 0, 0, 0, 0, 0, count(*) FROM shared_deals
    ORDER BY hypothesis_id
    """
).bindparams(
    bindparam("cutoff", type_=DateTime(timezone=True)),
    bindparam("own_emails", type_=ARRAY(Text())),
    bindparam(
        "gone",
        value=tuple(status.value for status in GONE_STATUSES),
        type_=Text(),
        expanding=True,
        literal_execute=True,
    ),
    bindparam(
        "answers",
        value=tuple(kind.value for kind in ANSWERS),
        type_=Text(),
        expanding=True,
        literal_execute=True,
    ),
)


async def niche_totals(
    session: AsyncSession, cutoff: datetime = CUTOFF, own_emails: Sequence[str] = ()
) -> list[NicheRow]:
    """Номер, лиды, первые письма, ответившие люди, передачи и разные сделки.

    В последнем поле строки 0 — число сделок с несколькими передачами
    по всем гипотезам вместе. Передача без номера входит только в передачи.
    """
    result = await session.execute(QUERY, {"cutoff": cutoff, "own_emails": list(own_emails)})
    return [
        (int(number), int(leads), int(sent), int(people), int(handed), int(deals))
        for number, leads, sent, people, handed, deals in result
    ]
