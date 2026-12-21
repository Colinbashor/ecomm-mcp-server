-- description: shoppers shown a brand ad on a brand-name search, split by whether they clicked it, and how many then bought the brand (any purchase, Amazon Insights) within 14 days
-- periods: month
--
-- The closest AMC gets to branded-search incrementality. AMC only sees
-- searches on which a brand sponsored ad served, so "searched for the brand and saw no
-- ad" is NOT observable here; the comparison is clicked vs shown-only on
-- branded searches. A shown-only shopper who still bought is the strongest
-- available evidence that the purchase did not need the click. Purchases come
-- from conversions_all, so organic purchases count. Combine with
-- search_path_split (purchases with no ad touch at all) for the full picture.
-- Impression and click events are separate rows in sponsored_ads_traffic, so
-- both are read (filtering on impressions > 0 alone drops every click:
-- verified 2026-12-21, the first run showed 0 clicks).
WITH b AS (
  SELECT user_id, MIN(event_dt_utc) AS first_seen,
    MAX(CASE WHEN clicks > 0 THEN 1 ELSE 0 END) AS clicked,
    SUM(impressions) AS impressions, SUM(clicks) AS clicks
  FROM sponsored_ads_traffic
  WHERE user_id IS NOT NULL AND (impressions > 0 OR clicks > 0)
    AND {{term_class(customer_search_term)}} IN ('brand', 'own_asin')
  GROUP BY user_id
),
buys AS (
  SELECT c.user_id, SUM(c.conversions) AS purchases, SUM(c.total_product_sales) AS product_sales,
    MAX(CASE WHEN c.new_to_brand THEN 1 ELSE 0 END) AS new_to_brand
  FROM conversions_all c JOIN b ON b.user_id = c.user_id
  WHERE c.event_category = 'purchase' AND c.event_dt_utc >= b.first_seen
    AND SECONDS_BETWEEN(b.first_seen, c.event_dt_utc) <= 1209600
  GROUP BY c.user_id
)
SELECT
  CASE WHEN b.clicked = 1 THEN 'clicked_brand_ad' ELSE 'shown_only' END AS exposure,
  COUNT(DISTINCT b.user_id) AS shoppers,
  SUM(b.impressions) AS impressions,
  SUM(b.clicks) AS clicks,
  COUNT(DISTINCT x.user_id) AS buyers,
  SUM(x.purchases) AS purchases,
  SUM(x.product_sales) AS product_sales,
  SUM(CASE WHEN x.new_to_brand = 1 THEN x.purchases ELSE 0 END) AS ntb_purchases
FROM b
LEFT JOIN buys x ON x.user_id = b.user_id
GROUP BY 1
