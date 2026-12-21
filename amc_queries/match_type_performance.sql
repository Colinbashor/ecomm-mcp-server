-- description: Sponsored Products and Brands results by keyword match type (broad, phrase, exact, or product/auto targeting = NULL)
-- periods: week, month
--
-- Traffic from sponsored_ads_traffic; purchases from attributed events by
-- traffic time (SP) and conversion time (SB). Two halves unioned with a
-- `part` column so each keeps its own grain: read traffic and conversions
-- rows side by side, do not add them.
WITH traffic AS (
  SELECT 'traffic' AS part, ad_product_type, match_type,
    COUNT(DISTINCT user_id) AS users,
    SUM(impressions) AS impressions, SUM(clicks) AS clicks,
    SUM(spend) / 100000000 AS spend,
    CAST(NULL AS DOUBLE) AS purchases, CAST(NULL AS DOUBLE) AS product_sales,
    CAST(NULL AS DOUBLE) AS ntb_purchases
  FROM sponsored_ads_traffic
  WHERE ad_product_type IN ('sponsored_products', 'sponsored_brands')
  GROUP BY ad_product_type, match_type
),
conv AS (
  SELECT 'conversions' AS part, ad_product_type, match_type,
    COUNT(DISTINCT CASE WHEN purchases > 0 THEN user_id END) AS users,
    CAST(NULL AS DOUBLE) AS impressions, CAST(NULL AS DOUBLE) AS clicks,
    CAST(NULL AS DOUBLE) AS spend,
    SUM(purchases) AS purchases, SUM(product_sales) AS product_sales,
    SUM(new_to_brand_purchases) AS ntb_purchases
  FROM (
    SELECT ad_product_type, match_type, user_id, purchases, product_sales, new_to_brand_purchases
    FROM amazon_attributed_events_by_traffic_time
    WHERE ad_product_type = 'sponsored_products'
    UNION ALL
    SELECT ad_product_type, match_type, user_id, purchases, product_sales, new_to_brand_purchases
    FROM amazon_attributed_events_by_conversion_time
    WHERE ad_product_type = 'sponsored_brands'
  ) e
  GROUP BY ad_product_type, match_type
)
SELECT * FROM traffic
UNION ALL
SELECT * FROM conv
