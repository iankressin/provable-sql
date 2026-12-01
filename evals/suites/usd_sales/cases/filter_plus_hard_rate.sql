SELECT
  o.order_date,
  COALESCE(SUM(o.gross_amount) FILTER (WHERE o.currency = 'USD'), 0)
    + COALESCE(SUM(o.gross_amount * 1.1) FILTER (WHERE o.currency <> 'USD'), 0) AS gross_revenue,
  COALESCE(SUM(o.gross_amount) FILTER (WHERE o.currency = 'USD'), 0) AS usd_sales
FROM orders o
GROUP BY o.order_date
