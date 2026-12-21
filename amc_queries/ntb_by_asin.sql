-- description: ad-attributed purchases and new-to-brand purchases per purchased ASIN (which products bring new customers in)
-- periods: week, month
--
-- tracked_asin = the ASIN bought. SP/SD by traffic time, SB by conversion
-- time (Amazon's guidance for matching the console), unioned and summed.
-- High ntb_share = a "gateway" ASIN that first-time buyers of the brand start with.
WITH ev AS (
  SELECT tracked_asin, user_id, purchases, product_sales,
    new_to_brand_purchases, new_to_brand_product_sales
  FROM amazon_attributed_events_by_traffic_time
  WHERE ad_product_type IN ('sponsored_products', 'sponsored_display') AND purchases > 0
  UNION ALL
  SELECT tracked_asin, user_id, purchases, product_sales,
    new_to_brand_purchases, new_to_brand_product_sales
  FROM amazon_attributed_events_by_conversion_time
  WHERE ad_product_type = 'sponsored_brands' AND purchases > 0
)
SELECT tracked_asin,
  COUNT(DISTINCT user_id) AS purchasers,
  SUM(purchases) AS purchases,
  SUM(product_sales) AS product_sales,
  SUM(new_to_brand_purchases) AS ntb_purchases,
  SUM(new_to_brand_product_sales) AS ntb_product_sales
FROM ev
GROUP BY tracked_asin
