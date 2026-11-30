SELECT
  o.order_date,
  SUM(o.gross_amount * o.fx_rate) AS gross_revenue,
  COALESCE(SUM(o.gross_amount) FILTER (WHERE o.currency = 'USD'), 0) AS usd_sales
FROM orders o
GROUP BY o.order_date
