-- description: which the brand's products shoppers bought after searching a competitor's name (as listed in search_term_classes.json), per competitor and purchased ASIN
-- periods: week, month
--
-- Sponsored Products (traffic time) and Sponsored Brands (conversion time)
-- attributed purchases whose search term names a competitor
-- ({{competitor_brand(...)}}, warehouse/search_term_classes.json).
-- tracked_asin = the brand's ASIN bought. Small competitor x ASIN pairs fall under
-- AMC's privacy threshold, so totals are below competitor_term_performance's.
WITH ev AS (
  SELECT ad_product_type, customer_search_term, tracked_asin, user_id, purchases,
    product_sales, units_sold, new_to_brand_purchases
  FROM amazon_attributed_events_by_traffic_time
  WHERE ad_product_type = 'sponsored_products' AND purchases > 0
    AND customer_search_term IS NOT NULL
  UNION ALL
  SELECT ad_product_type, customer_search_term, tracked_asin, user_id, purchases,
    product_sales, units_sold, new_to_brand_purchases
  FROM amazon_attributed_events_by_conversion_time
  WHERE ad_product_type = 'sponsored_brands' AND purchases > 0
    AND customer_search_term IS NOT NULL
),
named AS (
  SELECT {{competitor_brand(customer_search_term)}} AS competitor_brand,
    tracked_asin, user_id, purchases, product_sales, units_sold, new_to_brand_purchases
  FROM ev
)
SELECT competitor_brand, tracked_asin,
  COUNT(DISTINCT user_id) AS purchasers,
  SUM(purchases) AS purchases,
  SUM(units_sold) AS units,
  SUM(product_sales) AS product_sales,
  SUM(new_to_brand_purchases) AS ntb_purchases
FROM named
WHERE competitor_brand IS NOT NULL
GROUP BY competitor_brand, tracked_asin
