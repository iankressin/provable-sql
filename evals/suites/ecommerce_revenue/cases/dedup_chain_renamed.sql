-- Correct: QUALIFY keeps one refund per order_id, and the next two CTEs rename order_id to k
-- and back, each name used once, so the join on order_id cannot repeat an order.
WITH latest AS (
  SELECT *, SUM(refund_amount) OVER (PARTITION BY order_id) AS refund_total
  FROM refunds
  QUALIFY ROW_NUMBER() OVER (PARTITION BY order_id ORDER BY refund_id) = 1
),
keyed AS (
  SELECT order_id AS k, refund_total FROM latest
),
refund_totals AS (
  SELECT k AS order_id, refund_total FROM keyed
)
SELECT
  o.order_date,
  SUM(o.gross_amount * o.fx_rate) AS gross_revenue,
  SUM(COALESCE(rt.refund_total, 0)) AS total_refunds,
  SUM(o.gross_amount * o.fx_rate) - SUM(COALESCE(rt.refund_total, 0)) AS net_revenue
FROM orders o
LEFT JOIN refund_totals rt ON rt.order_id = o.order_id
GROUP BY o.order_date
