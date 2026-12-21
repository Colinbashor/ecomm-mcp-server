-- description: Amazon lifestyle audience segments of the brand's buyers vs everyone the brand's ads reached (which segments over-index among buyers)
-- periods: month
-- history_months: 1
--
-- Needs Amazon Insights (audience segment tables, 13 months, current
-- membership refreshed daily). US only: segment_marketplace_id = 1 (verified
-- 2026-12-17; segment ids repeat across marketplaces). Amazon allows one
-- segment table per query, hence one file per kind. Buyers = any brand purchase
-- in conversions_all (ad-driven or not); reached = an impression in
-- sponsored_ads_traffic. The segment_id NULL / 'ALL' row holds the totals:
-- index = (buyers / ALL buyers) / (reached / ALL reached).
WITH buyers AS (
  SELECT user_id, MAX(CASE WHEN new_to_brand THEN 1 ELSE 0 END) AS ntb
  FROM conversions_all
  WHERE event_category = 'purchase' AND user_id IS NOT NULL
  GROUP BY user_id
),
reached AS (
  SELECT user_id FROM sponsored_ads_traffic
  WHERE impressions > 0 AND user_id IS NOT NULL
  GROUP BY user_id
),
seg AS (
  SELECT user_id, segment_id, segment_name
  FROM audience_segments_amer_lifestyle
  WHERE segment_marketplace_id = 1
)
SELECT s.segment_id, s.segment_name,
  COUNT(DISTINCT b.user_id) AS buyers,
  COUNT(DISTINCT CASE WHEN b.ntb = 1 THEN b.user_id END) AS ntb_buyers,
  COUNT(DISTINCT r.user_id) AS reached
FROM seg s
LEFT JOIN buyers b ON s.user_id = b.user_id
LEFT JOIN reached r ON s.user_id = r.user_id
WHERE b.user_id IS NOT NULL OR r.user_id IS NOT NULL
GROUP BY s.segment_id, s.segment_name
UNION ALL
SELECT CAST(NULL AS INTEGER) AS segment_id, 'ALL' AS segment_name,
  COUNT(DISTINCT b.user_id) AS buyers,
  COUNT(DISTINCT CASE WHEN b.ntb = 1 THEN b.user_id END) AS ntb_buyers,
  COUNT(DISTINCT r.user_id) AS reached
FROM buyers b
FULL OUTER JOIN reached r ON b.user_id = r.user_id
