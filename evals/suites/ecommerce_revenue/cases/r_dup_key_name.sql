-- BUG: two columns are named order_id. ROW_NUMBER() keeps one row per refund_amount, the
-- second order_id, but rt.order_id binds to the first, the real order_id, which can repeat.
WITH refund_totals AS (
  SELECT
    order_id,
    refund_amount AS order_id,
    SUM(refund_amount) OVER (PARTITION BY order_id) AS refund_total
  FROM refunds
  QUALIFY ROW_NUMBER() OVER (PARTITION BY refund_amount ORDER BY refund_id) = 1
)
SELECT
  o.order_date,
  SUM(o.gross_amount * o.fx_rate) AS gross_revenue,
  SUM(COALESCE(rt.refund_total, 0)) AS total_refunds,
  SUM(o.gross_amount * o.fx_rate) - SUM(COALESCE(rt.refund_total, 0)) AS net_revenue
FROM orders o
LEFT JOIN refund_totals rt ON rt.order_id = o.order_id
GROUP BY o.order_date
