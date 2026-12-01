WITH joined AS (
  SELECT o.order_id, o.order_date, o.gross_amount * o.fx_rate AS amt, COALESCE(r.refund_amount, 0) AS ref
  FROM orders o
  LEFT JOIN refunds r ON r.order_id = o.order_id
),
lines AS (
  SELECT order_date, 0.0 AS amt, 0.0 AS ref
  FROM orders
  WHERE 1 = 0
  UNION ALL
  SELECT * EXCLUDE (order_id) FROM joined
)
SELECT
  order_date,
  SUM(amt) AS gross_revenue,
  SUM(ref) AS total_refunds,
  SUM(amt) - SUM(ref) AS net_revenue
FROM lines
GROUP BY order_date
