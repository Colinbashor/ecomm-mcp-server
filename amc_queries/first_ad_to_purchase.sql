-- description: ALL of the brand's purchasers (Amazon Insights) by days from their FIRST sponsored-ad touch in the window to their first purchase, with the first touch's ad type and search class
-- periods: month
--
-- time_to_conversion measures the lag from the touch AMC CREDITED; this
-- measures from the shopper's first impression or click of any brand sponsored
-- ad. Purchases come from conversions_all (every brand purchase, ad-credited or
-- not), so purchasers with no touch before buying land in first_ad 'none'.
-- Window caveat: touches before the window start are not visible, so a
-- purchase early in the month looks closer to its first ad than it was; read
-- the long-lag buckets as a floor. When several touches share the first
-- timestamp, first_ad and first_class each take the alphabetically first value.
WITH buys AS (
  SELECT user_id, MIN(event_dt_utc) AS buy_dt, SUM(conversions) AS purchases,
    SUM(total_product_sales) AS product_sales, MAX(CASE WHEN new_to_brand THEN 1 ELSE 0 END) AS new_to_brand
  FROM conversions_all
  WHERE event_category = 'purchase' AND user_id IS NOT NULL
  GROUP BY user_id
),
t AS (
  SELECT user_id, event_dt_utc AS dt, ad_product_type,
    CASE
      WHEN customer_search_term IS NULL THEN 'none'
      WHEN {{term_class(customer_search_term)}} IN ('brand', 'own_asin') THEN 'branded'
      ELSE 'non_branded'
    END AS cls
  FROM sponsored_ads_traffic
  WHERE user_id IS NOT NULL AND (impressions > 0 OR clicks > 0)
),
first AS (
  SELECT b.user_id, MIN(t.dt) AS first_dt
  FROM buys b JOIN t ON t.user_id = b.user_id
  WHERE t.dt <= b.buy_dt
  GROUP BY b.user_id
),
first_kind AS (
  SELECT f.user_id, f.first_dt, MIN(t.ad_product_type) AS first_ad, MIN(t.cls) AS first_class
  FROM first f JOIN t ON t.user_id = f.user_id AND t.dt = f.first_dt
  GROUP BY f.user_id, f.first_dt
)
SELECT
  COALESCE(k.first_ad, 'none') AS first_ad,
  COALESCE(k.first_class, 'none') AS first_class,
  CASE
    WHEN k.first_dt IS NULL THEN '0: no ad touch'
    WHEN SECONDS_BETWEEN(k.first_dt, b.buy_dt) < 86400 THEN '1: same day'
    WHEN SECONDS_BETWEEN(k.first_dt, b.buy_dt) < 259200 THEN '2: 1-3 days'
    WHEN SECONDS_BETWEEN(k.first_dt, b.buy_dt) < 604800 THEN '3: 3-7 days'
    WHEN SECONDS_BETWEEN(k.first_dt, b.buy_dt) < 1209600 THEN '4: 7-14 days'
    ELSE '5: 14+ days'
  END AS lag_bucket,
  b.new_to_brand,
  COUNT(DISTINCT b.user_id) AS purchasers,
  SUM(b.purchases) AS purchases,
  SUM(b.product_sales) AS product_sales
FROM buys b
LEFT JOIN first_kind k ON k.user_id = b.user_id
GROUP BY 1, 2, 3, 4
