SELECT o.order_date, SUM(o.gross_amount * fx.rate_to_usd) AS gross_revenue
FROM orders o
JOIN orders k ON k.order_id = o.order_id
JOIN fx_rates fx ON fx.currency = k.currency AND fx.rate_date = k.order_date
GROUP BY o.order_date
