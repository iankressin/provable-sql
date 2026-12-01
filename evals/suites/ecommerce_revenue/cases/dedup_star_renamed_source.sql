-- BUG: ranked names two columns rn, so DuckDB renames its RANK() to rn_1. SELECT * in
-- numbered brings that rn_1 in first, the ROW_NUMBER() written as rn_1 becomes rn_1_1, and
-- WHERE rn_1 = 1 keeps every refund tied for the largest amount.
WITH ranked AS (
  SELECT
    order_id,
    refund_id,
    SUM(refund_amount) OVER (PARTITION BY order_id) AS refund_total,
    0 AS rn,
    RANK() OVER (PARTITION BY order_id ORDER BY refund_amount DESC) AS rn
  FROM refunds
),
numbered AS (
  SELECT *, ROW_NUMBER() OVER (PARTITION BY order_id ORDER BY refund_id) AS rn_1 FROM ranked
),
refund_totals AS (
  SELECT order_id, refund_total FROM numbered WHERE rn_1 = 1
)
SELECT
  o.order_date,
  SUM(o.gross_amount * o.fx_rate) AS gross_revenue,
  SUM(COALESCE(rt.refund_total, 0)) AS total_refunds,
  SUM(o.gross_amount * o.fx_rate) - SUM(COALESCE(rt.refund_total, 0)) AS net_revenue
FROM orders o
LEFT JOIN refund_totals rt ON rt.order_id = o.order_id
GROUP BY o.order_date
