WITH lines AS (
  SELECT order_date, gross_amount * fx_rate AS amt, 0.0 AS ref
  FROM orders
  WHERE currency = 'USD'
  UNION ALL
  SELECT order_date, gross_amount * fx_rate AS amt, 0.0 AS ref
  FROM orders
  WHERE currency <> 'USD'
  UNION ALL
  SELECT o.order_date, 0.0 AS amt, r.refund_amount AS ref
  FROM refunds r
  JOIN orders o ON o.order_id = r.order_id
)
SELECT
  order_date,
  SUM(amt) AS gross_revenue,
  SUM(ref) AS total_refunds,
  SUM(amt) - SUM(ref) AS net_revenue
FROM lines
GROUP BY order_date
