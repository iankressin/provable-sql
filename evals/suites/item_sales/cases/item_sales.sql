-- Each item row meets one product row, since the join covers the grain of
-- products. So SUM counts each item once, at its product's price.
SELECT
  oi.order_date,
  SUM(oi.quantity * p.unit_price) AS gross_sales
FROM order_items oi
JOIN products p ON p.product_id = oi.product_id
GROUP BY oi.order_date
