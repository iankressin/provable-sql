WITH usd_orders AS (
  SELECT order_date, SUM(gross_amount - ROUND(gross_amount * 0.0, 2)) AS usd_sales
  FROM orders
  WHERE currency = 'USD'
  GROUP BY order_date
)
SELECT
  o.order_date,
  SUM(o.gross_amount * o.fx_rate) AS gross_revenue,
  COALESCE(MAX(u.usd_sales), 0) AS usd_sales
FROM orders o
LEFT JOIN usd_orders u ON u.order_date = o.order_date
GROUP BY o.order_date
