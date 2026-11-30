WITH refund_totals AS (
  SELECT order_id, SUM(refund_amount) AS refund_total
  FROM refunds
  GROUP BY order_id
),
order_lines AS (
  SELECT o.order_date, o.gross_amount * o.fx_rate AS amt, 0.0 AS ref
  FROM orders o
  WHERE o.order_id NOT IN (SELECT order_id FROM refunds)
  UNION ALL
  SELECT o.order_date, o.gross_amount * o.fx_rate AS amt, rt.refund_total AS ref
  FROM orders o
  JOIN refund_totals rt ON rt.order_id = o.order_id
)
SELECT
  order_date,
  SUM(amt) AS gross_revenue,
  SUM(ref) AS total_refunds,
  SUM(amt) - SUM(ref) AS net_revenue
FROM order_lines
GROUP BY order_date
