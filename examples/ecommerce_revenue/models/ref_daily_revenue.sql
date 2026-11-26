WITH daily_gross AS (
  SELECT order_date, SUM(gross_amount * fx_rate) AS gross_revenue
  FROM orders
  GROUP BY order_date
),
daily_refunds AS (
  SELECT o.order_date, SUM(r.refund_amount) AS total_refunds
  FROM refunds r
  JOIN orders o ON o.order_id = r.order_id
  GROUP BY o.order_date
)
SELECT
  g.order_date,
  g.gross_revenue,
  COALESCE(d.total_refunds, 0) AS total_refunds,
  g.gross_revenue - COALESCE(d.total_refunds, 0) AS net_revenue
FROM daily_gross g
LEFT JOIN daily_refunds d ON d.order_date = g.order_date
