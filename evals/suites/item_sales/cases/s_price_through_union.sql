WITH lines AS (
  SELECT oi.order_date, oi.quantity AS q, p.unit_price AS price
  FROM order_items oi
  JOIN products p ON p.product_id = oi.product_id
  UNION ALL
  SELECT order_date, 0.0, 0.0
  FROM order_items
  WHERE 1 = 0
)
SELECT order_date, SUM(q * price) AS gross_sales
FROM lines
GROUP BY order_date
