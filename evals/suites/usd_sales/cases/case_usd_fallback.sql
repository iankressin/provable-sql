SELECT
  o.order_date,
  SUM(
    CASE WHEN o.currency = 'USD' THEN o.gross_amount ELSE o.gross_amount * o.fx_rate END
  ) AS gross_revenue,
  SUM(CASE WHEN o.currency = 'USD' THEN o.gross_amount * o.fx_rate ELSE 0.0 END) AS usd_sales
FROM orders o
GROUP BY o.order_date
