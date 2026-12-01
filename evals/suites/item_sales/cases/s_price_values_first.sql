WITH lines AS (
  SELECT * FROM (VALUES (DATE '2026-01-01', 0.0, 0.0)) AS v(order_date, q, price) WHERE 1 = 0
  UNION ALL
  SELECT oi.order_date, oi.quantity AS q, p.unit_price AS price
  FROM order_items oi
  JOIN products p ON p.product_id = oi.product_id
)
SELECT order_date, SUM(q * price) AS gross_sales
FROM lines
GROUP BY order_date
