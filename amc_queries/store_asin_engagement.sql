-- description: your Brand Store engagement events per ASIN and event type (which products shoppers interact with in the store)
-- periods: week, month
-- history_months: 12
--
-- Needs Brand Store Insights (amazon_brand_store_engagement_events). event_type
-- and event_sub_type values are Amazon's (e.g. clicks on product widgets);
-- rows without an ASIN are store-level events.
SELECT asin, event_type, event_sub_type, widget_type,
  COUNT(DISTINCT user_id) AS users,
  COUNT(*) AS events
FROM amazon_brand_store_engagement_events
GROUP BY asin, event_type, event_sub_type, widget_type
