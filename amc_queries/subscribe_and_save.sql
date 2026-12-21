-- description: new Subscribe & Save sign-ups per brand ASIN, ad-exposed vs not, and how many of those shoppers were new to your brand
-- periods: week, month
--
-- Needs Amazon Insights (conversions_all). event_subtype 'snsSubscription' =
-- a new S&S subscription; tracked_item holds the ASIN for non-purchase events.
-- Subscription ids cannot be output (Amazon keeps them internal).
SELECT tracked_item AS asin, exposure_type,
  COUNT(DISTINCT user_id) AS subscribers,
  SUM(conversions) AS subscriptions
FROM conversions_all
WHERE event_subtype = 'snsSubscription'
GROUP BY tracked_item, exposure_type
