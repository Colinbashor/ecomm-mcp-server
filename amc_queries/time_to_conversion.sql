-- description: hours from the attributed ad touch to the purchase, bucketed, by ad type and touch (impression or click)
-- periods: week, month
--
-- One row per ad_product_type x touch x lag bucket. The touch is the traffic
-- event AMC credited with the purchase, not necessarily the shopper's first ad.
-- Window is by conversion time, so every purchase in the window is counted
-- once even if its ad was seen before the window started.
SELECT ad_product_type,
  traffic_event_subtype AS touch,
  CASE
    WHEN SECONDS_BETWEEN(traffic_event_dt, conversion_event_dt) < 3600 THEN '1: under 1h'
    WHEN SECONDS_BETWEEN(traffic_event_dt, conversion_event_dt) < 86400 THEN '2: 1h-1d'
    WHEN SECONDS_BETWEEN(traffic_event_dt, conversion_event_dt) < 259200 THEN '3: 1-3d'
    WHEN SECONDS_BETWEEN(traffic_event_dt, conversion_event_dt) < 604800 THEN '4: 3-7d'
    ELSE '5: 7-14d'
  END AS lag_bucket,
  COUNT(DISTINCT user_id) AS purchasers,
  SUM(purchases) AS purchases,
  SUM(product_sales) AS product_sales,
  SUM(new_to_brand_purchases) AS ntb_purchases
FROM amazon_attributed_events_by_conversion_time
WHERE purchases > 0
GROUP BY 1, 2, 3
