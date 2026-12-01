WITH pairs AS (
  SELECT o.order_date, o.currency, fx.currency AS rate_currency,
         o.gross_amount * fx.rate_to_usd AS amount_usd
  FROM orders o
  JOIN fx_rates fx ON fx.rate_date = o.order_date
)
SELECT order_date, SUM(amount_usd) AS gross_revenue
FROM pairs
WHERE currency = rate_currency
GROUP BY order_date
