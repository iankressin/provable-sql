-- BUG: DuckDB renames the second rn to rn_1 and the written rn_1 to rn_1_1, so WHERE rn_1 = 1
-- filters on the RANK(), which keeps every refund tied for the largest amount.
WITH refund_totals AS (
  SELECT order_id, refund_total
  FROM (
    SELECT
      order_id,
      SUM(refund_amount) OVER (PARTITION BY order_id) AS refund_total,
      0 AS rn,
      RANK() OVER (PARTITION BY order_id ORDER BY refund_amount DESC) AS rn,
      ROW_NUMBER() OVER (PARTITION BY order_id ORDER BY refund_id) AS rn_1
    FROM refunds
  )
  WHERE rn_1 = 1
)
SELECT
  o.order_date,
  SUM(o.gross_amount * o.fx_rate) AS gross_revenue,
  SUM(COALESCE(rt.refund_total, 0)) AS total_refunds,
  SUM(o.gross_amount * o.fx_rate) - SUM(COALESCE(rt.refund_total, 0)) AS net_revenue
FROM orders o
LEFT JOIN refund_totals rt ON rt.order_id = o.order_id
GROUP BY o.order_date
