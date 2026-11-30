-- Correct: ROW_NUMBER() ... = 1 keeps one row for each order_id, so the join on order_id
-- cannot repeat an order.
WITH refund_totals AS (
  SELECT order_id, refund_total
  FROM (
    SELECT
      order_id,
      SUM(refund_amount) OVER (PARTITION BY order_id) AS refund_total,
      ROW_NUMBER() OVER (PARTITION BY order_id ORDER BY refund_id) AS rn
    FROM refunds
  )
  WHERE rn = 1
)
SELECT
  o.order_date,
  SUM(o.gross_amount * o.fx_rate) AS gross_revenue,
  SUM(COALESCE(rt.refund_total, 0)) AS total_refunds,
  SUM(o.gross_amount * o.fx_rate) - SUM(COALESCE(rt.refund_total, 0)) AS net_revenue
FROM orders o
LEFT JOIN refund_totals rt ON rt.order_id = o.order_id
GROUP BY o.order_date
