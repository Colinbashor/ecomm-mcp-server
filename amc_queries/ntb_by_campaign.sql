-- description: attributed purchases and new-to-brand purchases per campaign (SP/SD by traffic time, SB by conversion time)
-- periods: week, month
--
-- Amazon's guidance for matching the console: Sponsored Products and Display
-- attribute by traffic time, Sponsored Brands by conversion time. Sales are in
-- the marketplace currency. purchases/product_sales are promoted-ASIN only;
-- the total_* columns add brand halo.
WITH sp_sd AS (
  SELECT ad_product_type, campaign_id, campaign,
    SUM(purchases) AS purchases,
    SUM(product_sales) AS product_sales,
    SUM(total_purchases) AS total_purchases,
    SUM(total_product_sales) AS total_product_sales,
    SUM(new_to_brand_purchases) AS ntb_purchases,
    SUM(new_to_brand_product_sales) AS ntb_product_sales
  FROM amazon_attributed_events_by_traffic_time
  WHERE ad_product_type IN ('sponsored_products', 'sponsored_display')
  GROUP BY ad_product_type, campaign_id, campaign
),
sb AS (
  SELECT ad_product_type, campaign_id, campaign,
    SUM(purchases) AS purchases,
    SUM(product_sales) AS product_sales,
    SUM(total_purchases) AS total_purchases,
    SUM(total_product_sales) AS total_product_sales,
    SUM(new_to_brand_purchases) AS ntb_purchases,
    SUM(new_to_brand_product_sales) AS ntb_product_sales
  FROM amazon_attributed_events_by_conversion_time
  WHERE ad_product_type = 'sponsored_brands'
  GROUP BY ad_product_type, campaign_id, campaign
)
SELECT * FROM sp_sd
UNION ALL
SELECT * FROM sb
