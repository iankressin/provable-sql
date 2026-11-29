-- BUG: unit mismatch (SEM002_UNIT_MISMATCH).
-- net_revenue subtracts refunds, which are in USD, from gross_amount, which is
-- in the order's own currency (USD, EUR or BRL). It never applies fx_rate.
-- Fix: convert first, as in gross_amount * fx_rate - refund_total.
WITH refund_totals AS (
  SELECT order_id, SUM(refund_amount) AS refund_total
  FROM refunds
  GROUP BY order_id
)
SELECT
  o.order_date,
  SUM(o.gross_amount * o.fx_rate) AS gross_revenue,
  SUM(COALESCE(rt.refund_total, 0)) AS total_refunds,
  SUM(o.gross_amount - COALESCE(rt.refund_total, 0)) AS net_revenue
FROM orders o
LEFT JOIN refund_totals rt ON rt.order_id = o.order_id
GROUP BY o.order_date
