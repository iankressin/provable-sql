SELECT order_date, SUM(gross_amount * fx.rate_to_usd) AS gross_revenue
FROM (SELECT * FROM orders)
JOIN fx_rates fx USING (currency)
WHERE fx.rate_date = order_date
GROUP BY order_date
