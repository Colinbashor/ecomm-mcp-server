-- description: shoppers by which ad types they saw (SP / SB / SD), and how many of each group bought
-- periods: week, month
--
-- One row per exposure combination, e.g. saw_sp=1, saw_sb=1, saw_sd=0. Compare
-- purchase rate across rows to see whether ad types work together. Exposure is
-- an impression in the window; purchases are any ad-attributed purchase in the
-- window by conversion time. The attributed-events table also holds
-- non-purchase conversions (rows with purchases = 0); the HAVING keeps
-- `purchasers` to shoppers who actually bought (without it, verified
-- 2026-12-17, purchasers came out ~5x purchases).
WITH exposure AS (
  SELECT user_id,
    MAX(CASE WHEN ad_product_type = 'sponsored_products' THEN 1 ELSE 0 END) AS saw_sp,
    MAX(CASE WHEN ad_product_type = 'sponsored_brands' THEN 1 ELSE 0 END) AS saw_sb,
    MAX(CASE WHEN ad_product_type = 'sponsored_display' THEN 1 ELSE 0 END) AS saw_sd
  FROM sponsored_ads_traffic
  WHERE user_id IS NOT NULL AND impressions > 0
  GROUP BY user_id
),
buyers AS (
  SELECT user_id,
    SUM(purchases) AS purchases,
    SUM(product_sales) AS product_sales,
    SUM(new_to_brand_purchases) AS ntb_purchases
  FROM amazon_attributed_events_by_conversion_time
  WHERE user_id IS NOT NULL
  GROUP BY user_id
  HAVING SUM(purchases) > 0
)
SELECT e.saw_sp, e.saw_sb, e.saw_sd,
  COUNT(DISTINCT e.user_id) AS users,
  COUNT(DISTINCT b.user_id) AS purchasers,
  SUM(b.purchases) AS purchases,
  SUM(b.product_sales) AS product_sales,
  SUM(b.ntb_purchases) AS ntb_purchases
FROM exposure e
LEFT JOIN buyers b ON e.user_id = b.user_id
GROUP BY e.saw_sp, e.saw_sb, e.saw_sd
