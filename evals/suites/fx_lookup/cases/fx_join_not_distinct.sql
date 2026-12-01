SELECT
  o.order_date,
  SUM(o.gross_amount * fx.rate_to_usd) AS gross_revenue
FROM orders o
JOIN fx_rates fx ON fx.currency IS NOT DISTINCT FROM o.currency AND fx.rate_date = o.order_date
GROUP BY o.order_date
