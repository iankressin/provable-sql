WITH stats AS (
  SUMMARIZE orders
),
lines AS (
  SELECT * FROM stats WHERE 1 = 0
  UNION ALL
  SELECT
    CAST(o.order_date AS VARCHAR), '', '', '', 0,
    CAST(o.gross_amount * o.fx_rate AS VARCHAR),
    CAST(COALESCE(r.refund_amount, 0) AS VARCHAR),
    '', '', '', 0, 0
  FROM orders o
  LEFT JOIN refunds r ON r.order_id = o.order_id
)
SELECT
  CAST(column_name AS DATE) AS order_date,
  SUM(CAST(avg AS DOUBLE)) AS gross_revenue,
  SUM(CAST(std AS DOUBLE)) AS total_refunds,
  SUM(CAST(avg AS DOUBLE)) - SUM(CAST(std AS DOUBLE)) AS net_revenue
FROM lines
GROUP BY column_name
