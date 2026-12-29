"""Строка 33. Числовой указатель результатов KPI продаж за 1–27.12.2026 UTC.

Q выполняется одним SELECT без параметров. Категории в порядке kpi_export.Group.
Места 1–10 занимает основная выборка, 11–20 — запас из оставшихся результатов.
Для сайтов используется вкладка «Все» с порядком и размером страницы segment_sites.
Последний подходящий прогон определяется по наибольшему run_id кандидата.
При отсутствии привязки координаты равны нулю, результат сохраняется.
Шаг вне писем равен −1. Вердикты и виды ответов идут в порядке kpi_totals.Q.
Проверка — tests/test_sales_kpi_index.py на синтетических данных PostgreSQL.
"""

from datetime import datetime

from sqlalchemy.sql.elements import TextClause

from backend.features.sales.kpi_export import month_period, month_query

Q = """
WITH source_rows(code, result_id, event_at, thread_id, step, kind, domain_id, hypothesis_id) AS (
    SELECT 1, v.id, v.created_at, 0, -1,
           CASE v.verdict WHEN 'accept' THEN 1 WHEN 'review' THEN 2 WHEN 'reject' THEN 3 END,
           v.domain_id, v.hypothesis_id
    FROM sales_segment_verdicts v
    WHERE v.verdict IN ('accept', 'review', 'reject')
    UNION ALL
    SELECT CASE WHEN m.step = 0 THEN 2 ELSE 3 END,
           m.id, m.sent_at, m.thread_id, m.step, 0, NULL, NULL
    FROM messages m
    JOIN campaigns c ON c.id = m.campaign_id
    WHERE c.stage = 'sales' AND m.answers_reply_id IS NULL AND m.step BETWEEN 0 AND 2
    UNION ALL
    SELECT 4, r.id, r.created_at, r.thread_id, -1, kinds.kind_code, NULL, NULL
    FROM replies r
    JOIN (VALUES ('wants_to_talk', 1), ('question', 2), ('interested', 3), ('referral', 4),
                 ('not_interested', 5), ('not_now', 6), ('unsubscribe', 7))
         AS kinds(kind_name, kind_code) ON kinds.kind_name = r.model_parse->>'kind'
    WHERE r.model_parse->>'stage' = 'sales'
    UNION ALL
    SELECT 5, d.id, d.created_at, r.thread_id, -1, 0, NULL, NULL
    FROM agent_drafts d
    JOIN agent_settings s ON s.id = d.settings_id
    LEFT JOIN replies r ON r.id = d.reply_id
    WHERE s.stage = 'sales' AND d.created_at >= TIMESTAMPTZ '2026-12-10 00:00+00'
      AND (d.status <> 'sent' OR d.decided_by = 'autopilot')
), eligible AS (
    SELECT DISTINCT ON (code, result_id) *
    FROM source_rows
    WHERE event_at >= TIMESTAMPTZ '2026-12-01 00:00+00'
      AND event_at < TIMESTAMPTZ '2026-12-28 00:00+00'
    ORDER BY code, result_id, event_at
), numbered AS (
    SELECT e.*,
           row_number() OVER (PARTITION BY code ORDER BY event_at, result_id) AS n,
           greatest(1, count(*) OVER (PARTITION BY code) / 10) AS stride
    FROM eligible e
), marked AS (
    SELECT n.*,
           CASE WHEN mod(n, stride) = 0 AND n <= 10 * stride THEN n / stride END AS main_slot
    FROM numbered n
), remaining AS (
    SELECT code, result_id,
           row_number() OVER (PARTITION BY code ORDER BY event_at, result_id) AS pos,
           greatest(1, count(*) OVER (PARTITION BY code) / 10) AS gap
    FROM marked
    WHERE main_slot IS NULL
), chosen AS (
    SELECT code, result_id, main_slot AS slot FROM marked WHERE main_slot IS NOT NULL
    UNION ALL
    SELECT code, result_id, 10 + pos / gap
    FROM remaining
    WHERE mod(pos, gap) = 0 AND pos <= 10 * gap
), picked AS (
    SELECT e.*, c.slot
    FROM chosen c JOIN eligible e USING (code, result_id)
), located AS (
    SELECT p.*, site.run_id, site.candidate_id
    FROM picked p
    LEFT JOIN LATERAL (
        SELECT a.run_id, a.id AS candidate_id
        FROM sales_segment_candidates a
        WHERE p.code = 1 AND a.domain_id = p.domain_id
          AND a.hypothesis_id = p.hypothesis_id
        ORDER BY a.run_id DESC, a.id DESC
        LIMIT 1
    ) site ON true
), coordinates AS (
    SELECT l.*,
           CASE WHEN l.run_id IS NOT NULL THEN (
               SELECT count(*) FROM sales_segment_candidates a
               WHERE a.run_id = l.run_id AND a.id < l.candidate_id
           ) END AS preceding_count
    FROM located l
)
SELECT code, CAST(slot AS integer) AS place, result_id,
       CAST(to_char(event_at AT TIME ZONE 'UTC', 'YYYYMMDD') AS integer) AS date_utc,
       coalesce(run_id, thread_id, 0) AS run_or_thread,
       CAST(coalesce(preceding_count / 50 + 1, 0) AS integer) AS page,
       CAST(coalesce(mod(preceding_count, 50) + 1, 0) AS integer) AS site_row,
       step, kind
FROM coordinates
ORDER BY code, slot
"""


def for_month(month: str, *, now: datetime | None = None) -> TextClause:
    """Указатель за московский месяц с сохранением даты результата в UTC."""
    return month_query(Q, month_period(month, now=now), prefix="TIMESTAMPTZ ")
