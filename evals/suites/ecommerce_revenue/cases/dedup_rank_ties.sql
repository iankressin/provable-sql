-- BUG: RANK() gives tied refunds the same rank, so RANK() = 1 can keep two rows for one order.
WITH refund_totals AS (
  SELECT
    order_id,
    SUM(refund_amount) OVER (PARTITION BY order_id) AS refund_total
  FROM refunds
  QUALIFY RANK() OVER (PARTITION BY order_id ORDER BY refund_amount DESC) = 1
)
SELECT
  o.order_date,
  SUM(o.gross_amount * o.fx_rate) AS gross_revenue,
  SUM(COALESCE(rt.refund_total, 0)) AS total_refunds,
  SUM(o.gross_amount * o.fx_rate) - SUM(COALESCE(rt.refund_total, 0)) AS net_revenue
FROM orders o
LEFT JOIN refund_totals rt ON rt.order_id = o.order_id
GROUP BY o.order_date
