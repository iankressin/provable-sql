WITH adj AS (
  SELECT * FROM (VALUES (DATE '2026-01-01', 0.0, 0.0)) AS v(order_date, amt, ref) WHERE 1 = 0
),
refs AS (
  SELECT * FROM adj
  UNION ALL
  SELECT o.order_date, 0.0 AS amt, r.refund_amount AS ref
  FROM refunds r
  JOIN orders o ON o.order_id = r.order_id
),
gross AS (
  SELECT * FROM adj
  UNION ALL
  SELECT order_date, gross_amount * fx_rate AS amt, 0.0 AS ref
  FROM orders
),
lines AS (
  SELECT * FROM gross
  UNION ALL
  SELECT * FROM refs
)
SELECT
  order_date,
  SUM(amt) AS gross_revenue,
  SUM(ref) AS total_refunds,
  SUM(amt) - SUM(ref) AS net_revenue
FROM lines
GROUP BY order_date
