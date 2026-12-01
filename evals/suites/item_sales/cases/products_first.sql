-- The same join with products written first. The join still covers the
-- grain of products, so each item row appears once.
SELECT
  oi.order_date,
  SUM(p.unit_price * oi.quantity) AS gross_sales
FROM products p
JOIN order_items oi ON oi.product_id = p.product_id
GROUP BY oi.order_date
