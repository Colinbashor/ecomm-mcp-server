-- description: Sponsored Products purchases and new-to-brand purchases per customer search term
-- periods: week, month
--
-- By traffic time (Amazon's guidance for SP). Search terms seen by fewer
-- shoppers than AMC's privacy threshold are dropped, so this lists the larger
-- terms only and its totals are below the account's.
SELECT customer_search_term,
  COUNT(DISTINCT user_id) AS purchasers,
  SUM(purchases) AS purchases,
  SUM(product_sales) AS product_sales,
  SUM(new_to_brand_purchases) AS ntb_purchases,
  SUM(new_to_brand_product_sales) AS ntb_product_sales
FROM amazon_attributed_events_by_traffic_time
WHERE ad_product_type = 'sponsored_products'
  AND purchases > 0
  AND customer_search_term IS NOT NULL
GROUP BY customer_search_term
