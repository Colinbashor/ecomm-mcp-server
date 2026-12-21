-- description: promoted-ASIN sales vs brand-halo sales (other brand ASINs bought after the ad) per campaign
-- periods: week, month
--
-- product_sales = the advertised ASINs; total_product_sales adds every other
-- same-brand ASIN the shopper bought within the attribution window. halo =
-- total - promoted. SP/SD by traffic time, SB by conversion time.
WITH ev AS (
  SELECT ad_product_type, campaign_id, campaign, purchases, product_sales,
    total_purchases, total_product_sales
  FROM amazon_attributed_events_by_traffic_time
  WHERE ad_product_type IN ('sponsored_products', 'sponsored_display')
  UNION ALL
  SELECT ad_product_type, campaign_id, campaign, purchases, product_sales,
    total_purchases, total_product_sales
  FROM amazon_attributed_events_by_conversion_time
  WHERE ad_product_type = 'sponsored_brands'
)
SELECT ad_product_type, campaign_id, campaign,
  SUM(purchases) AS promoted_purchases,
  SUM(product_sales) AS promoted_sales,
  SUM(total_purchases) - SUM(purchases) AS halo_purchases,
  SUM(total_product_sales) - SUM(product_sales) AS halo_sales,
  SUM(total_product_sales) AS total_sales
FROM ev
GROUP BY ad_product_type, campaign_id, campaign
