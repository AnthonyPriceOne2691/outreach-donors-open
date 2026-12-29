"""Собственный расход Hunter за цикл учётки и общий снимок в сотых кредита.

Код 1 — последний сохранённый потолок проверок или параметр fallback_cap
(число из hunter_cap.env_cap либо None). Коды 2–4 — использовано, доступно,
осталось. Неизвестные показатели отсутствуют в ответе.

Десятки 1–3 — проверки продаж, проверки контактов, поиск контактов.
Единицы 1–3 — факт, оценка, резерв. Код плюс 100 — сумма единиц расхода.
Границы цикла в UTC определяет дата следующего сброса снимка.
"""

SELECT = """
SELECT code, value
FROM (
    SELECT 1 AS code,
           COALESCE(
               (SELECT verify_cap FROM hunter_caps ORDER BY id DESC LIMIT 1),
               CAST(:fallback_cap AS bigint)
           ) AS value
    UNION ALL
    SELECT credit.code, CAST(credit.amount * 100 AS bigint)
    FROM hunter_account_snapshot AS account
    CROSS JOIN LATERAL (
        VALUES (2, account.credits_used),
               (3, account.credits_available),
               (4, account.credits_remaining)
    ) AS credit(code, amount)
    WHERE account.id = 1
    UNION ALL
    SELECT metric.code, metric.value
    FROM (
        SELECT operation.base + status.offset_code AS base_code,
               count(u.id) AS records,
               COALESCE(sum(u.units), 0) AS units
        FROM hunter_account_snapshot AS account
        CROSS JOIN (
            VALUES ('sales_verify', 10), ('contacts_verify', 20), ('contacts_search', 30)
        ) AS operation(name, base)
        CROSS JOIN (
            VALUES ('fact', 1), ('estimated', 2), ('reserved', 3)
        ) AS status(name, offset_code)
        LEFT JOIN usage_records AS u
          ON u.system = 'outreach-donors'
         AND u.provider = 'hunter'
         AND u.operation = operation.name
         AND u.state = status.name
         AND u.created_at >= (account.reset_on - INTERVAL '1 month') AT TIME ZONE 'UTC'
         AND u.created_at < CAST(account.reset_on AS timestamp) AT TIME ZONE 'UTC'
        WHERE account.id = 1
        GROUP BY operation.base, status.offset_code
    ) AS totals
    CROSS JOIN LATERAL (
        VALUES (totals.base_code, totals.records),
               (totals.base_code + 100, totals.units)
    ) AS metric(code, value)
) AS report
WHERE value IS NOT NULL
ORDER BY code
"""
