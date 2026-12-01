-- BUG: joins on category_id, which does not cover the grain of products, so an
-- item meets every product in its category and counts once for each.
SELECT
  oi.order_date,
  SUM(oi.quantity * p.unit_price) AS gross_sales
FROM order_items oi
JOIN products p ON p.category_id = oi.category_id
GROUP BY oi.order_date
