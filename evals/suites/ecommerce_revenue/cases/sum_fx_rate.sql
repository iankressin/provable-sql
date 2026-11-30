-- BUG: sum of a rate (SEM001_NON_ADDITIVE_AGG, SEM007_MIXED_UNIT_AGG).
-- SUM(gross_amount) * SUM(fx_rate) multiplies two totals. fx_rate is a rate
-- and its sum means nothing; a day's revenue is the sum of each order's
-- gross_amount * fx_rate. The first SUM also adds mixed currencies.
-- Fix: SUM(gross_amount * fx_rate).
WITH refund_totals AS (
  SELECT order_id, SUM(refund_amount) AS refund_total
  FROM refunds
  GROUP BY order_id
)
SELECT
  o.order_date,
  SUM(o.gross_amount) * SUM(o.fx_rate) AS gross_revenue,
  SUM(COALESCE(rt.refund_total, 0)) AS total_refunds,
  SUM(o.gross_amount) * SUM(o.fx_rate) - SUM(COALESCE(rt.refund_total, 0)) AS net_revenue
FROM orders o
LEFT JOIN refund_totals rt ON rt.order_id = o.order_id
GROUP BY o.order_date
