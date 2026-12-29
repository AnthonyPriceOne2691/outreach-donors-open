"""Число доменов отправки по источникам и в их объединении без раскрытия имён."""

SELECT = r"""
SELECT metric.code, metric.total
FROM (
    SELECT
        count(DISTINCT host) FILTER (WHERE source_id = 1) AS sender_domains,
        count(DISTINCT host) FILTER (WHERE source_id = 2) AS listed_domains,
        count(DISTINCT host) AS combined_domains,
        count(*) FILTER (WHERE source_id = 1 AND host IS NULL) AS missing_domains
    FROM (
        SELECT source_id,
               NULLIF(rtrim(lower(btrim(domain, E' \t\n\r\f')), '.'), '') AS host
        FROM (
            SELECT 1 AS source_id, domain FROM senders
            UNION ALL
            SELECT 2 AS source_id, domain FROM sending_domains
        ) AS sources
    ) AS normalized
) AS totals
CROSS JOIN LATERAL (
    VALUES (1, totals.sender_domains),
           (2, totals.listed_domains),
           (3, totals.combined_domains),
           (4, totals.missing_domains)
) AS metric(code, total)
ORDER BY metric.code
"""
