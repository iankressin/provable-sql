-- BUG: it numbers rows within each order_id and refund_amount pair, so ROW_NUMBER() ... = 1
-- keeps one row per distinct amount, and the join on order_id alone repeats an order with
-- two amounts.
WITH refund_totals AS (
  SELECT
    order_id,
    refund_amount,
    SUM(refund_amount) OVER (PARTITION BY order_id) AS refund_total
  FROM refunds
  QUALIFY ROW_NUMBER() OVER (PARTITION BY order_id, refund_amount ORDER BY refund_id) = 1
)
SELECT
  o.order_date,
  SUM(o.gross_amount * o.fx_rate) AS gross_revenue,
  SUM(COALESCE(rt.refund_total, 0)) AS total_refunds,
  SUM(o.gross_amount * o.fx_rate) - SUM(COALESCE(rt.refund_total, 0)) AS net_revenue
FROM orders o
LEFT JOIN refund_totals rt ON rt.order_id = o.order_id
GROUP BY o.order_date
