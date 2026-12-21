-- description: ad impressions, clicks, spend and attributed purchases by day of week and hour (advertiser time zone)
--
-- Traffic from sponsored_ads_traffic (event_day / event_hour); purchases by
-- the hour of the ad touch that got credit (traffic time). Read the two
-- `part` rows side by side.
SELECT 'traffic' AS part, event_day AS day_of_week, event_hour AS hour,
  SUM(impressions) AS impressions, SUM(clicks) AS clicks, SUM(spend) / 100000000 AS spend,
  CAST(NULL AS DOUBLE) AS purchases, CAST(NULL AS DOUBLE) AS product_sales
FROM sponsored_ads_traffic
GROUP BY event_day, event_hour
UNION ALL
SELECT 'conversions' AS part, traffic_event_day AS day_of_week, traffic_event_hour AS hour,
  CAST(NULL AS DOUBLE), CAST(NULL AS DOUBLE), CAST(NULL AS DOUBLE),
  SUM(purchases), SUM(product_sales)
FROM amazon_attributed_events_by_traffic_time
GROUP BY traffic_event_day, traffic_event_hour
