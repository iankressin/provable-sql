-- BUG: sums the unit price once per item and ignores the quantity.
SELECT
  oi.order_date,
  SUM(p.unit_price) AS gross_sales
FROM order_items oi
JOIN products p ON p.product_id = oi.product_id
GROUP BY oi.order_date
