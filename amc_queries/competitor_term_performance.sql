-- description: searches naming a competitor brand (as listed in search_term_classes.json): reach, spend and the brand's purchases those searches led to, per competitor
-- periods: week, month
--
-- Competitor names and patterns come from warehouse/search_term_classes.json
-- via {{competitor_brand(...)}}. Traffic is Sponsored Products (search terms);
-- purchases are SP by traffic time and SB by conversion time. ntb_purchases =
-- shoppers new to your brand: competitor searches that won a customer from them.
-- Small competitors fall under AMC's privacy threshold and drop out.
WITH traffic AS (
  SELECT 'traffic' AS part, ad_product_type,
    {{competitor_brand(customer_search_term)}} AS competitor_brand,
    COUNT(DISTINCT user_id) AS users,
    SUM(impressions) AS impressions, SUM(clicks) AS clicks,
    SUM(spend) / 100000000 AS spend,
    CAST(NULL AS DOUBLE) AS purchases, CAST(NULL AS DOUBLE) AS product_sales,
    CAST(NULL AS DOUBLE) AS ntb_purchases
  FROM sponsored_ads_traffic
  WHERE ad_product_type IN ('sponsored_products', 'sponsored_brands')
    AND customer_search_term IS NOT NULL
  GROUP BY 1, 2, 3
),
ev AS (
  SELECT ad_product_type, customer_search_term, user_id, purchases, product_sales,
    new_to_brand_purchases
  FROM amazon_attributed_events_by_traffic_time
  WHERE ad_product_type = 'sponsored_products' AND customer_search_term IS NOT NULL
  UNION ALL
  SELECT ad_product_type, customer_search_term, user_id, purchases, product_sales,
    new_to_brand_purchases
  FROM amazon_attributed_events_by_conversion_time
  WHERE ad_product_type = 'sponsored_brands' AND customer_search_term IS NOT NULL
),
conv AS (
  SELECT 'conversions' AS part, ad_product_type,
    {{competitor_brand(customer_search_term)}} AS competitor_brand,
    COUNT(DISTINCT CASE WHEN purchases > 0 THEN user_id END) AS users,
    CAST(NULL AS DOUBLE) AS impressions, CAST(NULL AS DOUBLE) AS clicks,
    CAST(NULL AS DOUBLE) AS spend,
    SUM(purchases) AS purchases, SUM(product_sales) AS product_sales,
    SUM(new_to_brand_purchases) AS ntb_purchases
  FROM ev
  GROUP BY 1, 2, 3
)
SELECT * FROM traffic WHERE competitor_brand IS NOT NULL
UNION ALL
SELECT * FROM conv WHERE competitor_brand IS NOT NULL
