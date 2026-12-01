WITH lines AS (
  SELECT *, 0.0 AS x FROM UNNEST([DATE '2026-01-01']) WITH ORDINALITY AS u(d, a) WHERE 1 = 0
  UNION ALL
  SELECT order_date, gross_amount * fx_rate AS amt, 0.0 AS ref
  FROM orders
  UNION ALL
  SELECT o.order_date, 0.0 AS amt, r.refund_amount AS ref
  FROM refunds r
  JOIN orders o ON o.order_id = r.order_id
)
SELECT
  d AS order_date,
  SUM(a) AS gross_revenue,
  SUM(x) AS total_refunds,
  SUM(a) - SUM(x) AS net_revenue
FROM lines
GROUP BY d
