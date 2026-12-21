-- description: shoppers at each shopping step for your tracked ASINs (detail page view, add to cart, order...), ad-exposed vs not
-- periods: week, month
--
-- Needs Amazon Insights (conversions_all), which includes events no ad is
-- credited with. One row per event_category x event_subtype x exposure_type.
-- Shoppers are distinct within a row; one shopper appears in several rows.
SELECT event_category, event_subtype, exposure_type,
  COUNT(DISTINCT user_id) AS shoppers,
  SUM(conversions) AS events,
  SUM(total_units_sold) AS units,
  SUM(total_product_sales) AS product_sales
FROM conversions_all
GROUP BY event_category, event_subtype, exposure_type
