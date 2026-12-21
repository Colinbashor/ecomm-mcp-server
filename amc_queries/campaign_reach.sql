-- description: unique shoppers reached per campaign, impressions, clicks, spend and average frequency
-- periods: week, month
--
-- spend in sponsored_ads_traffic is in microcents: divide by 100,000,000 for
-- the marketplace currency. reach is distinct shoppers with an impression.
SELECT ad_product_type, campaign_id, campaign,
  COUNT(DISTINCT CASE WHEN impressions > 0 THEN user_id END) AS reach,
  SUM(impressions) AS impressions,
  SUM(clicks) AS clicks,
  SUM(spend) / 100000000.0 AS spend,
  SUM(impressions) * 1.0 / NULLIF(COUNT(DISTINCT CASE WHEN impressions > 0 THEN user_id END), 0) AS avg_frequency
FROM sponsored_ads_traffic
GROUP BY ad_product_type, campaign_id, campaign
