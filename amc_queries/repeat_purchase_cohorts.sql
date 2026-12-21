-- description: Amazon buyers by first-purchase month over the trailing year, how many bought again, split by sponsored-ad exposure
-- lookback_days: 365
--
-- Needs the Amazon Retail Purchases paid feature (amazon_retail_purchases;
-- for a vendor its scope is Retail Analytics, Manufacturing view). Runs over
-- the 365 days ending with the run's window, so each weekly row set is a
-- fresh trailing-year snapshot: report the latest window, never sum windows.
-- first_year/first_month: the first purchase INSIDE that year (earlier buyers
-- look new). Not purchase_month_utc: that column is the month number (1-12)
-- only, so a 365-day window would merge two Decembers (verified 2026-12-17).
-- A purchase "day" is a distinct purchase date; repeat_buyers bought on 2+ days.
-- sales = units x unit_price (the table has no sales column). ad_exposed = saw
-- a sponsored-ads impression at any time in the year, before or after buying.
WITH per_user AS (
  SELECT user_id,
    MIN(purchase_date_utc) AS first_date,
    COUNT(DISTINCT purchase_date_utc) AS purchase_days,
    SUM(purchase_units_sold) AS units,
    SUM(purchase_units_sold * unit_price) AS sales
  FROM amazon_retail_purchases
  WHERE user_id IS NOT NULL
  GROUP BY user_id
),
exposed AS (
  SELECT DISTINCT user_id
  FROM sponsored_ads_traffic
  WHERE user_id IS NOT NULL AND impressions > 0
)
SELECT EXTRACT(YEAR FROM p.first_date) AS first_year,
  EXTRACT(MONTH FROM p.first_date) AS first_month,
  CASE WHEN e.user_id IS NULL THEN 0 ELSE 1 END AS ad_exposed,
  COUNT(DISTINCT p.user_id) AS buyers,
  COUNT(DISTINCT CASE WHEN p.purchase_days >= 2 THEN p.user_id END) AS repeat_buyers,
  SUM(p.purchase_days) AS purchase_days,
  SUM(p.units) AS units,
  SUM(p.sales) AS sales
FROM per_user p
LEFT JOIN exposed e ON p.user_id = e.user_id
GROUP BY 1, 2, 3
