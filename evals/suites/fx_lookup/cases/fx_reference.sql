WITH converted AS (
  SELECT o.order_date, o.gross_amount * fx.rate_to_usd AS amount_usd
  FROM orders o
  LEFT JOIN fx_rates fx ON fx.currency = o.currency AND fx.rate_date = o.order_date
)
SELECT order_date, SUM(amount_usd) AS gross_revenue
FROM converted
GROUP BY order_date
