WITH lines AS (
  SELECT * FROM (VALUES (DATE '2026-01-01', 0.0, 0.0)) AS v(d, a, x) WHERE 1 = 0
  UNION ALL
  SELECT o.order_date, o.gross_amount * o.fx_rate AS amt, COALESCE(r.refund_amount, 0) AS ref
  FROM orders o
  LEFT JOIN refunds r ON r.order_id = o.order_id
)
SELECT
  d AS order_date,
  SUM(a) AS gross_revenue,
  SUM(x) AS total_refunds,
  SUM(a) - SUM(x) AS net_revenue
FROM lines
GROUP BY d
