-- description: customers whose first purchase of the brand came through an ad (new-to-brand), by month acquired, and what they bought on Amazon over the rest of the year
-- lookback_days: 365
--
-- Needs Amazon Retail Purchases. Acquired = an ad-attributed purchase flagged
-- new_to_brand inside the 365-day window; acquired_month is its month. Value =
-- all their Amazon purchases of the brand in the window (amazon_retail_purchases,
-- ad-driven or not), including the first. Later months have had less time to
-- repurchase: compare months at equal age, not raw totals.
WITH acq AS (
  SELECT user_id, MIN(conversion_event_dt) AS acquired_at
  FROM amazon_attributed_events_by_conversion_time
  WHERE user_id IS NOT NULL AND new_to_brand_purchases > 0
  GROUP BY user_id
),
arp AS (
  SELECT user_id,
    COUNT(DISTINCT purchase_date_utc) AS purchase_days,
    SUM(purchase_units_sold) AS units,
    SUM(purchase_units_sold * unit_price) AS sales
  FROM amazon_retail_purchases
  WHERE user_id IS NOT NULL
  GROUP BY user_id
)
SELECT EXTRACT(YEAR FROM a.acquired_at) AS acquired_year,
  EXTRACT(MONTH FROM a.acquired_at) AS acquired_month,
  COUNT(DISTINCT a.user_id) AS customers,
  COUNT(DISTINCT CASE WHEN r.purchase_days >= 2 THEN a.user_id END) AS repeat_customers,
  SUM(r.purchase_days) AS purchase_days,
  SUM(r.units) AS units,
  SUM(r.sales) AS sales
FROM acq a
LEFT JOIN arp r ON a.user_id = r.user_id
GROUP BY 1, 2
