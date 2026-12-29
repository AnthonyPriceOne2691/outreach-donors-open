"""Число записей судьи по неделям обновления фактов в UTC.

Код 0 учитывает все записи, 1 — отсутствующий ключ verdict, 2 — пустую
строку, 3 — факты вне объекта JSON, 4 — неизвестное значение verdict.
Ответ содержит только понедельник ГГГГММДД, код и количество.
"""

SELECT = """
SELECT CAST(to_char(date_trunc('week', updated_at AT TIME ZONE 'UTC'), 'YYYYMMDD') AS integer)
           AS week_start,
       codes.code,
       count(*) AS total
FROM advertiser_judgements
CROSS JOIN LATERAL (
    VALUES (0),
           (CASE
                WHEN jsonb_typeof(facts) IS DISTINCT FROM 'object' THEN 3
                WHEN NOT (facts ? 'verdict') THEN 1
                WHEN facts ->> 'verdict' = '' THEN 2
                WHEN facts ->> 'verdict' IN ('write', 'skip', 'unclear') THEN NULL
                ELSE 4
            END)
) AS codes(code)
WHERE codes.code IS NOT NULL
GROUP BY week_start, codes.code
ORDER BY week_start, codes.code
"""
