-- description: ad-attributed purchases, sales and new-to-brand by ad type and placement, split view vs click
-- periods: week, month
--
-- SP/SD by traffic time, SB by conversion time. traffic_event_subtype tells
-- whether the credited touch was an impression (AD_IMP) or a click (AD_CLICK).
WITH ev AS (
  SELECT ad_product_type, placement_type, traffic_event_subtype, user_id,
    purchases, product_sales, new_to_brand_purchases, detail_page_view, add_to_cart
  FROM amazon_attributed_events_by_traffic_time
  WHERE ad_product_type IN ('sponsored_products', 'sponsored_display')
  UNION ALL
  SELECT ad_product_type, placement_type, traffic_event_subtype, user_id,
    purchases, product_sales, new_to_brand_purchases, detail_page_view, add_to_cart
  FROM amazon_attributed_events_by_conversion_time
  WHERE ad_product_type = 'sponsored_brands'
)
SELECT ad_product_type, placement_type, traffic_event_subtype,
  COUNT(DISTINCT CASE WHEN purchases > 0 THEN user_id END) AS purchasers,
  SUM(purchases) AS purchases,
  SUM(product_sales) AS product_sales,
  SUM(new_to_brand_purchases) AS ntb_purchases,
  SUM(detail_page_view) AS detail_page_views,
  SUM(add_to_cart) AS add_to_cart
FROM ev
GROUP BY ad_product_type, placement_type, traffic_event_subtype
