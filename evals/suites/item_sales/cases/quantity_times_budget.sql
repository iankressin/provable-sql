-- BUG: multiplies the quantity by an additive per-product total, not a price.
SELECT
  oi.order_date,
  SUM(oi.quantity * p.fixed_budget) AS gross_sales
FROM order_items oi
JOIN products p ON p.product_id = oi.product_id
GROUP BY oi.order_date
