SELECT
  oi.order_date,
  SUM(oi.quantity * (SELECT p.unit_price FROM products p WHERE p.product_id = oi.product_id))
    AS gross_sales
FROM order_items oi
GROUP BY oi.order_date
