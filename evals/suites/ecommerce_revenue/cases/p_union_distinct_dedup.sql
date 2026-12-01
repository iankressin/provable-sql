WITH order_set AS (
  SELECT o.order_id, o.order_date, o.gross_amount * o.fx_rate AS amt
  FROM orders o
  JOIN refunds r ON r.order_id = o.order_id
  UNION
  SELECT order_id, order_date, gross_amount * fx_rate AS amt
  FROM orders
  WHERE order_id NOT IN (SELECT order_id FROM refunds)
),
lines AS (
  SELECT order_date, amt, 0.0 AS ref
  FROM order_set
  UNION ALL
  SELECT o.order_date, 0.0 AS amt, r.refund_amount AS ref
  FROM refunds r
  JOIN orders o ON o.order_id = r.order_id
)
SELECT
  order_date,
  SUM(amt) AS gross_revenue,
  SUM(ref) AS total_refunds,
  SUM(amt) - SUM(ref) AS net_revenue
FROM lines
GROUP BY order_date
