-- BUG: the column list renames d's columns by position, so t.order_id is the constant c, not
-- the order_id that QUALIFY keeps one row for, and the join repeats order o1.
WITH d AS (
  SELECT order_id, SUM(refund_amount) OVER (PARTITION BY order_id) AS refund_total, 'o1' AS c
  FROM refunds
  QUALIFY ROW_NUMBER() OVER (PARTITION BY order_id ORDER BY refund_id) = 1
),
refund_totals AS (
  SELECT order_id, refund_total FROM d AS t(c, refund_total, order_id)
)
SELECT
  o.order_date,
  SUM(o.gross_amount * o.fx_rate) AS gross_revenue,
  SUM(COALESCE(rt.refund_total, 0)) AS total_refunds,
  SUM(o.gross_amount * o.fx_rate) - SUM(COALESCE(rt.refund_total, 0)) AS net_revenue
FROM orders o
LEFT JOIN refund_totals rt ON rt.order_id = o.order_id
GROUP BY o.order_date
