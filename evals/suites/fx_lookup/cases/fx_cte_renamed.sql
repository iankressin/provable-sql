WITH o AS (
  SELECT order_date, currency AS ccy, gross_amount FROM orders
)
SELECT
  o.order_date,
  SUM(o.gross_amount * fx.rate_to_usd) AS gross_revenue
FROM o
JOIN fx_rates fx ON fx.currency = o.ccy AND fx.rate_date = o.order_date
GROUP BY o.order_date
