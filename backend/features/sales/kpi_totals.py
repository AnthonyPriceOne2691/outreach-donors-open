"""Строка 33. Итоги пяти категорий KPI продаж за 1–27 декабря 2026 года UTC.

Q хранит согласованный запрос без изменений. Коды от 1 до 5 соответствуют
оценке сегмента, первому письму, добивкам, классификации и черновикам агента.
Проверка — tests/test_sales_kpi_totals.py на временных таблицах PostgreSQL.
Эталон — JSON из kpi_export без исключений и заранее рассчитанные итоги.
"""

from datetime import datetime

from sqlalchemy.sql.elements import TextClause

from backend.features.sales.kpi_export import month_period, month_query

Q = (
    "WITH r(k,i,t) AS (SELECT 1,id,created_at FROM sales_segment_verdicts "
    "WHERE verdict IN ('accept','review','reject') UNION ALL SELECT CASE WHEN step=0 "
    "THEN 2 ELSE 3 END,m.id,m.sent_at FROM messages m JOIN campaigns c ON c.id=m.campaign_id "
    "WHERE c.stage='sales' AND answers_reply_id IS NULL AND step BETWEEN 0 AND 2 "
    "UNION ALL SELECT 4,id,created_at FROM replies WHERE model_parse->>'stage'='sales' "
    "AND model_parse->>'kind' IN ('wants_to_talk','question','interested','referral',"
    "'not_interested','not_now','unsubscribe') UNION ALL SELECT 5,d.id,d.created_at "
    "FROM agent_drafts d JOIN agent_settings s ON s.id=d.settings_id WHERE s.stage='sales' "
    "AND d.created_at>='2026-12-10 00:00+00' AND (d.status<>'sent' OR d.decided_by='autopilot')) "
    "SELECT code,count(DISTINCT i) total,greatest(0,10-count(DISTINCT i)) shortage "
    "FROM generate_series(1,5) g(code) LEFT JOIN r ON k=code AND t>='2026-12-01 00:00+00' "
    "AND t<'2026-12-28 00:00+00' GROUP BY code ORDER BY code"
)


def for_month(month: str, *, now: datetime | None = None) -> TextClause:
    """Итоги всех пяти категорий за календарный месяц Москвы."""
    return month_query(Q, month_period(month, now=now))
