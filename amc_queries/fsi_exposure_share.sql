-- description: ALL purchases of your tracked ASINs (Amazon Insights), split by whether the buyer saw a brand ad in the prior 28 days, and new-to-brand
-- periods: week, month
--
-- Needs the Amazon Insights paid feature (table conversions_all). Unlike the
-- attributed-events tables it includes purchases no ad is credited with, so
-- ad_exposed / non_ad_exposed is the share of the brand's Amazon buyers that
-- sponsored ads touched. Tracked ASINs = advertised ASINs plus same-brand
-- halo ASINs. Event times in this table are UTC only.
SELECT exposure_type, new_to_brand,
  COUNT(DISTINCT user_id) AS purchasers,
  SUM(conversions) AS purchases,
  SUM(total_units_sold) AS units,
  SUM(total_product_sales) AS product_sales
FROM conversions_all
WHERE event_category = 'purchase'
GROUP BY exposure_type, new_to_brand
