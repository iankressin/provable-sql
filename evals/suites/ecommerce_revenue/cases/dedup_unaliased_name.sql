-- BUG: DuckDB names the unaliased (rk) rk, so the ROW_NUMBER() written as rk becomes rk_1,
-- and WHERE rk = 1 filters on the RANK(), which keeps every refund tied for the largest amount.
WITH ranked AS (
  SELECT *, RANK() OVER (PARTITION BY order_id ORDER BY refund_amount DESC) AS rk FROM refunds
),
numbered AS (
  SELECT
    order_id,
    SUM(refund_amount) OVER (PARTITION BY order_id) AS refund_total,
    (rk),
    ROW_NUMBER() OVER (PARTITION BY order_id ORDER BY refund_id) AS rk
  FROM ranked
),
refund_totals AS (
  SELECT order_id, refund_total FROM numbered WHERE rk = 1
)
SELECT
  o.order_date,
  SUM(o.gross_amount * o.fx_rate) AS gross_revenue,
  SUM(COALESCE(rt.refund_total, 0)) AS total_refunds,
  SUM(o.gross_amount * o.fx_rate) - SUM(COALESCE(rt.refund_total, 0)) AS net_revenue
FROM orders o
LEFT JOIN refund_totals rt ON rt.order_id = o.order_id
GROUP BY o.order_date
