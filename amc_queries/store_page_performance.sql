-- description: your Brand Store pages: visitors, page views and average dwell time per page
-- periods: week, month
-- history_months: 12
--
-- Needs Brand Store Insights. Pages seen by fewer shoppers than AMC's privacy
-- threshold are dropped.
SELECT store_name, page_id, page_title,
  COUNT(DISTINCT user_id) AS visitors,
  COUNT(DISTINCT visit_id) AS visits,
  COUNT(*) AS page_views,
  AVG(dwell_time) AS avg_dwell_time
FROM amazon_brand_store_page_views
GROUP BY store_name, page_id, page_title
