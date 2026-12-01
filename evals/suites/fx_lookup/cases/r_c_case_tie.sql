SELECT
  o.order_date,
  SUM(CASE WHEN fx.currency = o.currency THEN o.gross_amount * fx.rate_to_usd ELSE 0 END) AS gross_revenue
FROM orders o
JOIN fx_rates fx ON fx.rate_date = o.order_date
GROUP BY o.order_date
