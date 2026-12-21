-- description: which ASINs shoppers bought after clicking an ad for a given ASIN (same ASIN = direct, other = cross-sell)
-- periods: week, month
--
-- Advertised ASIN = an ASIN whose sponsored ad the shopper clicked in the
-- window; purchased ASIN = any ad-attributed purchase in the window. A shopper
-- who clicked ads for two ASINs counts under both, so rows overlap: compare
-- shares within an advertised ASIN, do not sum across them. Pairs with fewer
-- shoppers than AMC's threshold are dropped; monthly windows keep more pairs.
WITH clicked AS (
  SELECT DISTINCT user_id, creative_asin AS advertised_asin
  FROM sponsored_ads_traffic
  WHERE user_id IS NOT NULL AND clicks > 0 AND creative_asin IS NOT NULL
),
bought AS (
  SELECT user_id, tracked_asin AS purchased_asin,
    SUM(purchases) AS purchases,
    SUM(product_sales) AS product_sales
  FROM amazon_attributed_events_by_conversion_time
  WHERE user_id IS NOT NULL AND purchases > 0
  GROUP BY user_id, tracked_asin
)
SELECT c.advertised_asin, b.purchased_asin,
  CASE WHEN c.advertised_asin = b.purchased_asin THEN 1 ELSE 0 END AS same_asin,
  COUNT(DISTINCT c.user_id) AS purchasers,
  SUM(b.purchases) AS purchases,
  SUM(b.product_sales) AS product_sales
FROM clicked c
JOIN bought b ON c.user_id = b.user_id
GROUP BY 1, 2, 3
