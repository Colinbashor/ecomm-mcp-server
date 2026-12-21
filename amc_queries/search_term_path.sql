-- description: SP search terms that started a path to purchase: shoppers whose FIRST click in the window came from the term, and how many of them later bought (any ad credit)
-- periods: week, month
--
-- First click per shopper from sponsored_ads_traffic (Sponsored Products,
-- clicks only; search terms are present for SP there). Purchasers = any
-- ad-attributed purchase at or after that first click, by conversion time.
-- Terms clicked first by fewer shoppers than the privacy threshold drop out.
WITH clicks AS (
  SELECT user_id, customer_search_term, event_dt,
    ROW_NUMBER() OVER (PARTITION BY user_id ORDER BY event_dt) AS rn
  FROM sponsored_ads_traffic
  WHERE ad_product_type = 'sponsored_products' AND clicks > 0
    AND user_id IS NOT NULL AND customer_search_term IS NOT NULL
),
firsts AS (
  SELECT user_id, customer_search_term, event_dt AS first_click
  FROM clicks WHERE rn = 1
),
buys AS (
  SELECT user_id, MIN(conversion_event_dt) AS first_buy,
    SUM(purchases) AS purchases, SUM(product_sales) AS product_sales,
    SUM(new_to_brand_purchases) AS ntb_purchases
  FROM amazon_attributed_events_by_conversion_time
  WHERE purchases > 0 AND user_id IS NOT NULL
  GROUP BY user_id
)
SELECT f.customer_search_term,
  COUNT(DISTINCT f.user_id) AS first_clickers,
  COUNT(DISTINCT CASE WHEN b.first_buy >= f.first_click THEN f.user_id END) AS purchasers,
  SUM(CASE WHEN b.first_buy >= f.first_click THEN b.purchases ELSE 0 END) AS purchases,
  SUM(CASE WHEN b.first_buy >= f.first_click THEN b.product_sales ELSE 0 END) AS product_sales,
  SUM(CASE WHEN b.first_buy >= f.first_click THEN b.ntb_purchases ELSE 0 END) AS ntb_purchases
FROM firsts f
LEFT JOIN buys b ON f.user_id = b.user_id
GROUP BY f.customer_search_term
