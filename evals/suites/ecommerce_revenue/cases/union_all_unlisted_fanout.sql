WITH adj AS (
  SELECT * FROM (VALUES (DATE '2026-01-01', 0.0, 0.0)) AS v(order_date, amt, ref) WHERE 1 = 0
),
fanned AS (
  SELECT * FROM adj
  UNION ALL
  SELECT o.order_date, o.gross_amount * o.fx_rate AS amt, COALESCE(r.refund_amount, 0) AS ref
  FROM orders o
  LEFT JOIN refunds r ON r.order_id = o.order_id
),
lines AS (
  SELECT * FROM adj
  UNION ALL
  SELECT * FROM fanned
)
SELECT
  order_date,
  SUM(amt) AS gross_revenue,
  SUM(ref) AS total_refunds,
  SUM(amt) - SUM(ref) AS net_revenue
FROM lines
GROUP BY order_date
