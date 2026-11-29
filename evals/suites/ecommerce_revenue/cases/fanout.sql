-- BUG: join fan-out (SEM003_UNSAFE_JOIN_FANOUT).
-- The query joins each order to its raw refund rows before it sums. An order
-- with two refunds appears twice, so its gross amount counts twice.
-- Fix: sum refunds per order_id in a CTE first, as mart_daily_revenue.sql does.
SELECT
  o.order_date,
  SUM(o.gross_amount * o.fx_rate) AS gross_revenue,
  COALESCE(SUM(r.refund_amount), 0) AS total_refunds,
  SUM(o.gross_amount * o.fx_rate) - COALESCE(SUM(r.refund_amount), 0) AS net_revenue
FROM orders o
LEFT JOIN refunds r ON r.order_id = o.order_id
GROUP BY o.order_date
