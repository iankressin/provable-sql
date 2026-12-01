SELECT
  o.order_date,
  SUM(fx.rate_to_usd * o.gross_amount) AS gross_revenue
FROM orders o, fx_rates fx
WHERE fx.currency = o.currency AND fx.rate_date = o.order_date
GROUP BY o.order_date
