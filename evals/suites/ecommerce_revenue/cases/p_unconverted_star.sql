WITH gross AS (
  SELECT order_date, gross_amount AS amt, 0.0 AS ref
  FROM orders
),
refs AS (
  SELECT o.order_date, 0.0 AS amt, r.refund_amount AS ref
  FROM refunds r
  JOIN orders o ON o.order_id = r.order_id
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
