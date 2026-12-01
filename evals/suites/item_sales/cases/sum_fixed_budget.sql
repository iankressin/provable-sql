-- BUG: fixed_budget is a total per product, and the join repeats it once per item.
SELECT
  oi.order_date,
  SUM(p.fixed_budget) AS gross_sales
FROM order_items oi
JOIN products p ON p.product_id = oi.product_id
GROUP BY oi.order_date
