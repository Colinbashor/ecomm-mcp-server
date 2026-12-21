-- description: search-term class (brand / competitor / non-brand / ASIN pages) by placement and match type: spend and attributed purchases
-- periods: week, month
--
-- Same classes as term_class_performance. Grain: part x ad_product_type x
-- placement_type x match_type x term_class. Traffic part is Sponsored
-- Products only (search terms); conversions cover SP (traffic time) and SB
-- (conversion time). Small combinations drop under AMC's privacy threshold,
-- so totals here are below term_class_performance's.
WITH traffic AS (
  SELECT 'traffic' AS part, ad_product_type, placement_type, match_type,
    {{term_class(customer_search_term)}} AS term_class,
    COUNT(DISTINCT user_id) AS users,
    SUM(impressions) AS impressions, SUM(clicks) AS clicks,
    SUM(spend) / 100000000 AS spend,
    CAST(NULL AS DOUBLE) AS purchases, CAST(NULL AS DOUBLE) AS product_sales,
    CAST(NULL AS DOUBLE) AS ntb_purchases
  FROM sponsored_ads_traffic
  WHERE ad_product_type = 'sponsored_products'
  GROUP BY 1, 2, 3, 4, 5
),
ev AS (
  SELECT ad_product_type, placement_type, match_type, customer_search_term, user_id,
    purchases, product_sales, new_to_brand_purchases
  FROM amazon_attributed_events_by_traffic_time
  WHERE ad_product_type = 'sponsored_products'
  UNION ALL
  SELECT ad_product_type, placement_type, match_type, customer_search_term, user_id,
    purchases, product_sales, new_to_brand_purchases
  FROM amazon_attributed_events_by_conversion_time
  WHERE ad_product_type = 'sponsored_brands'
),
conv AS (
  SELECT 'conversions' AS part, ad_product_type, placement_type, match_type,
    {{term_class(customer_search_term)}} AS term_class,
    COUNT(DISTINCT CASE WHEN purchases > 0 THEN user_id END) AS users,
    CAST(NULL AS DOUBLE) AS impressions, CAST(NULL AS DOUBLE) AS clicks,
    CAST(NULL AS DOUBLE) AS spend,
    SUM(purchases) AS purchases, SUM(product_sales) AS product_sales,
    SUM(new_to_brand_purchases) AS ntb_purchases
  FROM ev
  GROUP BY 1, 2, 3, 4, 5
)
SELECT * FROM traffic
UNION ALL
SELECT * FROM conv
