WITH refund_totals AS (
  SELECT order_id, SUM(refund_amount) AS refund_total
  FROM refunds
  GROUP BY order_id
),
daily AS (
  SELECT
    o.order_date,
    COUNT(*) AS orders,
    SUM(o.gross_amount * o.fx_rate) AS gross_revenue,
    SUM(COALESCE(rt.refund_total, 0)) AS total_refunds,
    SUM(o.gross_amount * o.fx_rate) - SUM(COALESCE(rt.refund_total, 0)) AS net_revenue
  FROM orders o
  LEFT JOIN refund_totals rt ON rt.order_id = o.order_id
  GROUP BY o.order_date
)
SELECT * EXCLUDE (orders) FROM daily
