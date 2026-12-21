-- description: your Brand Store visitors, visits, page views and dwell time by how shoppers arrived (ingress), channel and device
-- periods: week, month
-- history_months: 12
--
-- Needs the Brand Store Insights paid feature (amazon_brand_store_page_views,
-- 13 months retained, UTC dates). The table has no metric columns: visits are
-- distinct visit_id, page views are rows. dwell_time's unit is not stated in
-- the docs (assumed seconds).
SELECT ingress_type, channel, device_type,
  COUNT(DISTINCT user_id) AS visitors,
  COUNT(DISTINCT visit_id) AS visits,
  COUNT(*) AS page_views,
  AVG(dwell_time) AS avg_dwell_time
FROM amazon_brand_store_page_views
GROUP BY ingress_type, channel, device_type
