"""Записи проверок адресов и текущие ожидания по дню начала в UTC."""

SELECT = """
SELECT CAST(to_char(calendar.day, 'YYYYMMDD') AS integer) AS day,
       coalesce(checks.sales_count, 0) AS sales_verify,
       coalesce(checks.contacts_count, 0) AS contacts_verify,
       coalesce(waiting.lead_count, 0) AS waiting_leads
FROM (
    SELECT DATE '2026-12-09' + n AS day
    FROM generate_series(0, 18) AS days(n)
) AS calendar
LEFT JOIN (
    SELECT CAST(created_at AT TIME ZONE 'UTC' AS date) AS day,
           count(*) FILTER (WHERE operation = 'sales_verify') AS sales_count,
           count(*) FILTER (WHERE operation = 'contacts_verify') AS contacts_count
    FROM usage_records
    WHERE system = 'outreach-donors'
      AND provider = 'hunter'
      AND operation IN ('sales_verify', 'contacts_verify')
      AND created_at >= TIMESTAMPTZ '2026-12-09 00:00:00+00'
      AND created_at < TIMESTAMPTZ '2026-12-28 00:00:00+00'
    GROUP BY CAST(created_at AT TIME ZONE 'UTC' AS date)
) AS checks ON checks.day = calendar.day
LEFT JOIN (
    SELECT CAST(verify_since AT TIME ZONE 'UTC' AS date) AS day,
           count(*) AS lead_count
    FROM sales_leads
    WHERE verify_since >= TIMESTAMPTZ '2026-12-09 00:00:00+00'
      AND verify_since < TIMESTAMPTZ '2026-12-28 00:00:00+00'
    GROUP BY CAST(verify_since AT TIME ZONE 'UTC' AS date)
) AS waiting ON waiting.day = calendar.day
ORDER BY calendar.day
"""
