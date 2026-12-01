-- BUG: REPLACE puts a constant in order_id after QUALIFY keeps one refund per real order, so
-- rt.order_id is 'o1' on every row and the join repeats order o1.
WITH refund_totals AS (
  SELECT * REPLACE ('o1' AS order_id), SUM(refund_amount) OVER (PARTITION BY order_id) AS refund_total
  FROM refunds
  QUALIFY ROW_NUMBER() OVER (PARTITION BY order_id ORDER BY refund_id) = 1
)
SELECT
  o.order_date,
  SUM(o.gross_amount * o.fx_rate) AS gross_revenue,
  SUM(COALESCE(rt.refund_total, 0)) AS total_refunds,
  SUM(o.gross_amount * o.fx_rate) - SUM(COALESCE(rt.refund_total, 0)) AS net_revenue
FROM orders o
LEFT JOIN refund_totals rt ON rt.order_id = o.order_id
GROUP BY o.order_date
