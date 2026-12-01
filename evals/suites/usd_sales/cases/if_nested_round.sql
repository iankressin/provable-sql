SELECT
  o.order_date,
  SUM(IF(o.currency = 'USD', o.gross_amount, IF(o.gross_amount > 5, o.gross_amount * o.fx_rate, ROUND(o.gross_amount, 2)))) AS gross_revenue,
  SUM(CASE WHEN o.currency = 'USD' THEN o.gross_amount * o.fx_rate ELSE 0.0 END) AS usd_sales
FROM orders o
GROUP BY o.order_date
