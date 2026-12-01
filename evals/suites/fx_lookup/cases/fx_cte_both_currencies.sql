WITH j AS (
  SELECT o.order_date, o.currency, o.gross_amount, fx.currency AS rate_currency, fx.rate_to_usd
  FROM orders o
  JOIN fx_rates fx ON fx.currency = o.currency AND fx.rate_date = o.order_date
)
SELECT order_date, SUM(gross_amount * rate_to_usd) AS gross_revenue
FROM j
GROUP BY order_date
