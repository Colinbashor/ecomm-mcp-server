-- description: days from an Amazon buyer's first to second purchase over the trailing year, bucketed (the reorder cycle)
-- lookback_days: 365
--
-- Needs the Amazon Retail Purchases paid feature. Uses distinct purchase
-- dates per buyer within the 365 days ending with the run's window; buyers
-- with one purchase date are not in the result. Report the latest window.
WITH days AS (
  SELECT DISTINCT user_id, purchase_date_utc AS d
  FROM amazon_retail_purchases
  WHERE user_id IS NOT NULL
),
firsts AS (
  SELECT user_id, MIN(d) AS d1 FROM days GROUP BY user_id
),
seconds AS (
  SELECT f.user_id, f.d1, MIN(x.d) AS d2
  FROM firsts f
  JOIN days x ON x.user_id = f.user_id AND x.d > f.d1
  GROUP BY f.user_id, f.d1
)
SELECT
  CASE
    WHEN DATE_DIFF(d2, d1) <= 7 THEN '1: 1-7d'
    WHEN DATE_DIFF(d2, d1) <= 30 THEN '2: 8-30d'
    WHEN DATE_DIFF(d2, d1) <= 60 THEN '3: 31-60d'
    WHEN DATE_DIFF(d2, d1) <= 90 THEN '4: 61-90d'
    WHEN DATE_DIFF(d2, d1) <= 180 THEN '5: 91-180d'
    ELSE '6: 181-365d'
  END AS gap_bucket,
  COUNT(DISTINCT user_id) AS buyers
FROM seconds
GROUP BY 1
