"""Число строк журнала проверок Hunter за 1–27 декабря 2026 года по UTC.

Оценка отражает возможную потерю платного ответа. Причина потери в строке
расхода не хранится. Считаем записи каждого состояния независимо от units.
"""

FACTS_LOST_SQL = """
SELECT
    CAST(to_char(d.day_utc, 'YYYYMMDD') AS integer) AS day_utc,
    count(*) FILTER (WHERE u.operation = 'sales_verify' AND u.state = 'fact') AS sales_fact,
    count(*) FILTER (WHERE u.operation = 'sales_verify' AND u.state = 'estimated') AS sales_estimated,
    count(*) FILTER (WHERE u.operation = 'sales_verify' AND u.state = 'reserved') AS sales_reserved,
    count(*) FILTER (WHERE u.operation = 'contacts_verify' AND u.state = 'fact') AS contacts_fact,
    count(*) FILTER (
        WHERE u.operation = 'contacts_verify' AND u.state = 'estimated'
    ) AS contacts_estimated,
    count(*) FILTER (
        WHERE u.operation = 'contacts_verify' AND u.state = 'reserved'
    ) AS contacts_reserved
FROM generate_series(
    TIMESTAMP '2026-12-01', TIMESTAMP '2026-12-27', INTERVAL '1 day'
) AS d(day_utc)
LEFT JOIN usage_records AS u
    ON u.system = 'outreach-donors'
    AND u.provider = 'hunter'
    AND u.operation IN ('sales_verify', 'contacts_verify')
    AND u.created_at >= (d.day_utc AT TIME ZONE 'UTC')
    AND u.created_at < ((d.day_utc + INTERVAL '1 day') AT TIME ZONE 'UTC')
GROUP BY d.day_utc
ORDER BY d.day_utc
"""
