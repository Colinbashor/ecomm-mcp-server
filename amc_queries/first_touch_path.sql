-- description: for shoppers who bought, which ad type they saw FIRST in the window and which types they saw before buying
-- periods: week, month
--
-- Touches are impressions or clicks in sponsored_ads_traffic before the
-- shopper's first ad-attributed purchase in the window (by conversion time).
-- first_touch is the ad type of the earliest touch; saw_* flags every type
-- touched before the purchase. Shoppers whose first touch fell before the
-- window start look like they started later.
WITH buy AS (
  SELECT user_id, MIN(conversion_event_dt) AS first_buy,
    SUM(purchases) AS purchases, SUM(product_sales) AS product_sales,
    SUM(new_to_brand_purchases) AS ntb_purchases
  FROM amazon_attributed_events_by_conversion_time
  WHERE user_id IS NOT NULL AND purchases > 0
  GROUP BY user_id
),
touch AS (
  SELECT t.user_id,
    MIN(CASE WHEN t.ad_product_type = 'sponsored_products' THEN t.event_dt END) AS sp_first,
    MIN(CASE WHEN t.ad_product_type = 'sponsored_brands' THEN t.event_dt END) AS sb_first,
    MIN(CASE WHEN t.ad_product_type = 'sponsored_display' THEN t.event_dt END) AS sd_first
  FROM sponsored_ads_traffic t
  JOIN buy b ON t.user_id = b.user_id
  WHERE t.event_dt <= b.first_buy AND (t.impressions > 0 OR t.clicks > 0)
  GROUP BY t.user_id
)
SELECT
  CASE
    WHEN sp_first IS NOT NULL AND (sb_first IS NULL OR sp_first <= sb_first)
         AND (sd_first IS NULL OR sp_first <= sd_first) THEN 'sponsored_products'
    WHEN sb_first IS NOT NULL AND (sd_first IS NULL OR sb_first <= sd_first) THEN 'sponsored_brands'
    WHEN sd_first IS NOT NULL THEN 'sponsored_display'
    ELSE 'none'
  END AS first_touch,
  CASE WHEN sp_first IS NULL THEN 0 ELSE 1 END AS saw_sp,
  CASE WHEN sb_first IS NULL THEN 0 ELSE 1 END AS saw_sb,
  CASE WHEN sd_first IS NULL THEN 0 ELSE 1 END AS saw_sd,
  COUNT(DISTINCT b.user_id) AS purchasers,
  SUM(b.purchases) AS purchases,
  SUM(b.product_sales) AS product_sales,
  SUM(b.ntb_purchases) AS ntb_purchases
FROM buy b
LEFT JOIN touch t ON b.user_id = t.user_id
GROUP BY 1, 2, 3, 4
