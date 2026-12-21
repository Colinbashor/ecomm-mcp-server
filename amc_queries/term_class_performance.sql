-- description: spend, reach and attributed purchases by search-term class (own brand, competitor, non-brand category, own/other ASIN pages) per ad type
-- periods: week, month
--
-- Classes come from warehouse/search_term_classes.json via {{term_class(...)}}
-- (expanded by amc_runner.py), so they are applied inside AMC before small
-- terms fall under the privacy threshold. Traffic search terms exist for
-- Sponsored Products only (SB/SD traffic is no_search_term); purchases use
-- SP by traffic time and SB by conversion time. Read the traffic and
-- conversions parts side by side; do not add them.
WITH traffic AS (
  SELECT 'traffic' AS part, ad_product_type,
    {{term_class(customer_search_term)}} AS term_class,
    COUNT(DISTINCT user_id) AS users,
    SUM(impressions) AS impressions, SUM(clicks) AS clicks,
    SUM(spend) / 100000000 AS spend,
    CAST(NULL AS DOUBLE) AS purchases, CAST(NULL AS DOUBLE) AS product_sales,
    CAST(NULL AS DOUBLE) AS ntb_purchases, CAST(NULL AS DOUBLE) AS ntb_product_sales
  FROM sponsored_ads_traffic
  WHERE ad_product_type IN ('sponsored_products', 'sponsored_brands')
  GROUP BY 1, 2, 3
),
ev AS (
  SELECT ad_product_type, customer_search_term, user_id, purchases, product_sales,
    new_to_brand_purchases, new_to_brand_product_sales
  FROM amazon_attributed_events_by_traffic_time
  WHERE ad_product_type = 'sponsored_products'
  UNION ALL
  SELECT ad_product_type, customer_search_term, user_id, purchases, product_sales,
    new_to_brand_purchases, new_to_brand_product_sales
  FROM amazon_attributed_events_by_conversion_time
  WHERE ad_product_type = 'sponsored_brands'
),
conv AS (
  SELECT 'conversions' AS part, ad_product_type,
    {{term_class(customer_search_term)}} AS term_class,
    COUNT(DISTINCT CASE WHEN purchases > 0 THEN user_id END) AS users,
    CAST(NULL AS DOUBLE) AS impressions, CAST(NULL AS DOUBLE) AS clicks,
    CAST(NULL AS DOUBLE) AS spend,
    SUM(purchases) AS purchases, SUM(product_sales) AS product_sales,
    SUM(new_to_brand_purchases) AS ntb_purchases,
    SUM(new_to_brand_product_sales) AS ntb_product_sales
  FROM ev
  GROUP BY 1, 2, 3
)
SELECT * FROM traffic
UNION ALL
SELECT * FROM conv
