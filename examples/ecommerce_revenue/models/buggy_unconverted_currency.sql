-- BUG: sum over mixed currencies (SEM007_MIXED_UNIT_AGG).
-- SUM(gross_amount) adds USD, EUR and BRL amounts as if they were one unit,
-- so gross_revenue and net_revenue are not in USD.
-- Fix: sum gross_amount * fx_rate instead.
WITH refund_totals AS (
  SELECT order_id, SUM(refund_amount) AS refund_total
  FROM refunds
  GROUP BY order_id
)
SELECT
  o.order_date,
  SUM(o.gross_amount) AS gross_revenue,
  SUM(COALESCE(rt.refund_total, 0)) AS total_refunds,
  SUM(o.gross_amount) - SUM(COALESCE(rt.refund_total, 0)) AS net_revenue
FROM orders o
LEFT JOIN refund_totals rt ON rt.order_id = o.order_id
GROUP BY o.order_date
