-- Prices each item in a CTE, then sums the line amounts by day.
WITH line_amounts AS (
  SELECT oi.order_date, oi.quantity * p.unit_price AS amount
  FROM order_items oi
  JOIN products p ON p.product_id = oi.product_id
)
SELECT order_date, SUM(amount) AS gross_sales
FROM line_amounts
GROUP BY order_date
