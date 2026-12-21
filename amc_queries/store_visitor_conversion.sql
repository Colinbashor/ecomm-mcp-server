-- description: your Brand Store visitors by ingress, and how many bought a brand product after their first visit in the window (ad-driven or not)
-- periods: week, month
-- history_months: 12
--
-- Needs Brand Store Insights and Amazon Insights (conversions_all, which
-- includes purchases no ad is credited with). A purchase counts only if it is
-- at or after the shopper's first store visit in the window. A visitor who
-- arrived by several ingress types counts under each (first visit time is per
-- ingress), so do not sum visitors across rows.
WITH visits AS (
  SELECT user_id, ingress_type, MIN(event_dt_utc) AS first_visit
  FROM amazon_brand_store_page_views
  WHERE user_id IS NOT NULL
  GROUP BY user_id, ingress_type
),
buys AS (
  SELECT user_id, event_dt_utc, conversions, total_product_sales, new_to_brand
  FROM conversions_all
  WHERE event_category = 'purchase' AND user_id IS NOT NULL
)
SELECT v.ingress_type,
  COUNT(DISTINCT v.user_id) AS visitors,
  COUNT(DISTINCT b.user_id) AS purchasers,
  SUM(b.conversions) AS purchases,
  SUM(b.total_product_sales) AS product_sales,
  SUM(CASE WHEN b.new_to_brand THEN b.conversions ELSE 0 END) AS ntb_purchases
FROM visits v
LEFT JOIN buys b ON b.user_id = v.user_id AND b.event_dt_utc >= v.first_visit
GROUP BY v.ingress_type
