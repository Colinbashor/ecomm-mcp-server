-- description: purchase rate by how many sponsored-ad impressions a shopper saw in the window
-- periods: week, month
--
-- One row per impression bucket. purchase_rate = purchasers / users. Shoppers
-- who see more ads are often already shopping the brand, so read this as
-- association, not the effect of adding impressions.
WITH freq AS (
  SELECT user_id, SUM(impressions) AS imps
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
SELECT
  CASE
    WHEN f.imps = 1 THEN '01: 1'
    WHEN f.imps = 2 THEN '02: 2'
    WHEN f.imps = 3 THEN '03: 3'
    WHEN f.imps <= 5 THEN '04: 4-5'
    WHEN f.imps <= 10 THEN '05: 6-10'
    WHEN f.imps <= 20 THEN '06: 11-20'
    ELSE '07: 21+'
  END AS impression_bucket,
  COUNT(DISTINCT f.user_id) AS users,
  COUNT(DISTINCT b.user_id) AS purchasers,
  SUM(f.imps) AS impressions,
  SUM(b.purchases) AS purchases,
  SUM(b.product_sales) AS product_sales,
  SUM(b.ntb_purchases) AS ntb_purchases
FROM freq f
LEFT JOIN buyers b ON f.user_id = b.user_id
GROUP BY 1
