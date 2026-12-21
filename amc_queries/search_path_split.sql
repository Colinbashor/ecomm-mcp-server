-- description: ALL of the brand's purchases (Amazon Insights) split by the last sponsored-ad touch before them: branded or non-branded search, clicked or only seen, other ad, or no ad. Estimates branded/non-branded organic vs paid
-- periods: month
--
-- Needs Amazon Insights (conversions_all), which includes purchases no ad is
-- credited with. For each purchase, looks back 14 days at the buyer's
-- sponsored ad impressions and clicks. A click wins over an impression; the
-- latest click (or, with no click, the latest impression) names the path:
--   branded_click / nonbranded_click: close to paid search
--   branded_seen / nonbranded_seen: saw a brand ad on that kind of search but
--     did not click it, then bought: a proxy for organic search
--   other_click / other_seen: the touch had no search term (Sponsored Brands
--     and Sponsored Display traffic carry none)
--   no_ad: no sponsored ad touch in the 14 days
-- seen_lag splits impression-only paths into under 1 day and 1-14 days.
-- Branded = term classes brand and own_asin; non-branded = non_brand,
-- competitor and other_asin (the same split as term_class_performance).
-- Touches before the window start are not seen, so purchases early in the
-- month lean towards no_ad.
WITH buys AS (
  SELECT user_id, event_dt_utc AS buy_dt, conversions, total_units_sold,
    total_product_sales, new_to_brand
  FROM conversions_all
  WHERE event_category = 'purchase' AND user_id IS NOT NULL
),
t AS (
  SELECT user_id, event_dt_utc AS dt, clicks,
    CASE
      WHEN {{term_class(customer_search_term)}} IN ('brand', 'own_asin') THEN 'B'
      WHEN {{term_class(customer_search_term)}} IN ('non_brand', 'competitor', 'other_asin') THEN 'N'
      ELSE 'O'
    END AS cls
  FROM sponsored_ads_traffic
  WHERE user_id IS NOT NULL AND (impressions > 0 OR clicks > 0)
),
touch AS (
  SELECT b.user_id, b.buy_dt,
    MAX(CASE WHEN t.clicks > 0 THEN t.dt END) AS last_click,
    MAX(CASE WHEN t.clicks > 0 AND t.cls = 'B' THEN t.dt END) AS b_click,
    MAX(CASE WHEN t.clicks > 0 AND t.cls = 'N' THEN t.dt END) AS n_click,
    MAX(t.dt) AS last_seen,
    MAX(CASE WHEN t.cls = 'B' THEN t.dt END) AS b_seen,
    MAX(CASE WHEN t.cls = 'N' THEN t.dt END) AS n_seen
  FROM buys b
  JOIN t ON t.user_id = b.user_id
  WHERE t.dt <= b.buy_dt AND SECONDS_BETWEEN(t.dt, b.buy_dt) <= 1209600
  GROUP BY b.user_id, b.buy_dt
),
paths AS (
  SELECT b.user_id, b.conversions, b.total_units_sold, b.total_product_sales, b.new_to_brand,
    CASE
      WHEN x.last_click IS NOT NULL AND x.b_click = x.last_click THEN 'branded_click'
      WHEN x.last_click IS NOT NULL AND x.n_click = x.last_click THEN 'nonbranded_click'
      WHEN x.last_click IS NOT NULL THEN 'other_click'
      WHEN x.last_seen IS NOT NULL AND x.b_seen = x.last_seen THEN 'branded_seen'
      WHEN x.last_seen IS NOT NULL AND x.n_seen = x.last_seen THEN 'nonbranded_seen'
      WHEN x.last_seen IS NOT NULL THEN 'other_seen'
      ELSE 'no_ad'
    END AS path,
    CASE
      WHEN x.last_click IS NOT NULL OR x.last_seen IS NULL THEN 'n/a'
      WHEN SECONDS_BETWEEN(x.last_seen, b.buy_dt) <= 86400 THEN 'under_1d'
      ELSE '1_14d'
    END AS seen_lag
  FROM buys b
  LEFT JOIN touch x ON x.user_id = b.user_id AND x.buy_dt = b.buy_dt
)
SELECT path, seen_lag, new_to_brand,
  COUNT(DISTINCT user_id) AS purchasers,
  SUM(conversions) AS purchases,
  SUM(total_units_sold) AS units,
  SUM(total_product_sales) AS product_sales
FROM paths
GROUP BY path, seen_lag, new_to_brand
