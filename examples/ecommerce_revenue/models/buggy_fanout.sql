SELECT
  o.order_date,
  SUM(o.gross_amount * o.fx_rate) AS gross_revenue,
  COALESCE(SUM(r.refund_amount), 0) AS total_refunds,
  SUM(o.gross_amount * o.fx_rate) - COALESCE(SUM(r.refund_amount), 0) AS net_revenue
FROM orders o
LEFT JOIN refunds r ON r.order_id = o.order_id
GROUP BY o.order_date
