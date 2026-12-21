-- description: impressions, clicks, spend and reach by ad type and placement (top of search, product pages, off Amazon...)
-- periods: week, month
--
-- From sponsored_ads_traffic. placement_type values are Amazon's (e.g. 'Top of
-- Search on-Amazon', 'Detail Page on-Amazon'); spend is in microcents, so
-- /1e8 gives dollars. Pair with placement_conversion for purchases.
SELECT ad_product_type, placement_type,
  COUNT(DISTINCT user_id) AS reach,
  SUM(impressions) AS impressions,
  SUM(clicks) AS clicks,
  SUM(spend) / 100000000 AS spend
FROM sponsored_ads_traffic
GROUP BY ad_product_type, placement_type
