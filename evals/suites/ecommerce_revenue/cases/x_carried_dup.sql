-- BUG: d keeps one row per order_id, but refund_totals names two columns order_id. DuckDB
-- binds rt.order_id to the first, MIN(order_id) OVER (), which is the same on every row.
WITH d AS (
  SELECT *, SUM(refund_amount) OVER (PARTITION BY order_id) AS refund_total
  FROM refunds
  QUALIFY ROW_NUMBER() OVER (PARTITION BY order_id ORDER BY refund_id) = 1
),
refund_totals AS (
  SELECT MIN(order_id) OVER () AS order_id, order_id, refund_total FROM d
)
SELECT
  o.order_date,
  SUM(o.gross_amount * o.fx_rate) AS gross_revenue,
  SUM(COALESCE(rt.refund_total, 0)) AS total_refunds,
  SUM(o.gross_amount * o.fx_rate) - SUM(COALESCE(rt.refund_total, 0)) AS net_revenue
FROM orders o
LEFT JOIN refund_totals rt ON rt.order_id = o.order_id
GROUP BY o.order_date
