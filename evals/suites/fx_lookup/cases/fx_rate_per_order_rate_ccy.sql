WITH r AS (
  SELECT o.order_id, fx.currency AS rate_currency, fx.rate_to_usd
  FROM orders o
  JOIN fx_rates fx ON fx.currency = o.currency AND fx.rate_date = o.order_date
)
SELECT o.order_date, SUM(o.gross_amount * r.rate_to_usd) AS gross_revenue
FROM orders o
JOIN r ON r.order_id = o.order_id
GROUP BY o.order_date
