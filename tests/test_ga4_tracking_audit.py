"""ga4_tracking_audit.py pure logic: ratio flags, GA4 value-definition
classification, duplicate counting, transaction-id matching (order names or
numeric ids), the online-order filter and drift detection. Hermetic."""
from __future__ import annotations

import unittest
from datetime import date

import ga4_tracking_audit as A

# total 59.17 = subtotal 48.00 + shipping 7.00 + tax 4.17
ORDER = {"total": 59.17, "subtotal": 48.00, "shipping": 7.00, "tax": 4.17}


class RatioTests(unittest.TestCase):
    def test_flags_outside_the_band(self) -> None:
        self.assertEqual(A.flag_ratio(0.87, 0.80, 0.92), "")
        self.assertEqual(A.flag_ratio(0.30, 0.80, 0.92), "LOW")
        self.assertEqual(A.flag_ratio(1.07, 0.80, 0.92), "HIGH")
        self.assertEqual(A.flag_ratio(None, 0.80, 0.92), "no data")

    def test_ratio_guards_zero(self) -> None:
        self.assertIsNone(A.ratio(5, 0))
        self.assertEqual(A.ratio(87, 100), 0.87)

    def test_month_bounds_and_last_full_month(self) -> None:
        self.assertEqual(A.month_bounds("2024-02"), ("2024-02-01", "2024-02-29"))
        self.assertEqual(A.month_bounds("2026-12"), ("2026-12-01", "2026-12-31"))
        self.assertEqual(A.last_full_month(date(2026, 12, 1)), "2026-11")
        self.assertEqual(A.last_full_month(date(2027, 1, 15)), "2026-12")


class ValueDefinitionTests(unittest.TestCase):
    def test_classifies_each_definition_to_the_cent(self) -> None:
        self.assertEqual(A.classify_value(59.17, ORDER), ["total"])
        self.assertEqual(A.classify_value(48.00, ORDER), ["subtotal"])
        self.assertEqual(A.classify_value(55.00, ORDER), ["total_minus_tax"])
        self.assertEqual(A.classify_value(52.17, ORDER), ["total_minus_shipping"])
        self.assertEqual(A.classify_value(50.00, ORDER), [])

    def test_dominant_definition_needs_a_majority(self) -> None:
        pairs = [(48.00, ORDER)] * 6 + [(59.17, ORDER)] * 2
        s = A.summarize_values(pairs)
        self.assertEqual(s["subtotal"]["exact"], 6)
        self.assertEqual(A.dominant_definition(s, len(pairs)), "subtotal")
        mixed = A.summarize_values([(48.00, ORDER), (59.17, ORDER), (50.0, ORDER)])
        self.assertEqual(A.dominant_definition(mixed, 3), "unclear")

    def test_median_ratio_shows_the_gap(self) -> None:
        s = A.summarize_values([(48.00, ORDER)] * 3)
        self.assertAlmostEqual(s["total"]["median_ratio"], 48.00 / 59.17)


class DuplicateAndMatchTests(unittest.TestCase):
    def test_counts_duplicates_and_missing_ids(self) -> None:
        rows = [("1001", 1), ("1002", 2), ("(not set)", 3), ("", 1), ("1003", 1)]
        self.assertEqual(A.count_duplicates(rows), (3, 1, 4))

    def test_matches_names_and_numeric_ids(self) -> None:
        by_name = {"100123": "5000000000001"}
        ids = {"5000000000001", "6000000000002"}
        self.assertEqual(A.match_transaction("100123", by_name, ids), "5000000000001")
        self.assertEqual(A.match_transaction("#100123", by_name, ids), "5000000000001")
        self.assertEqual(A.match_transaction("6000000000002", by_name, ids), "6000000000002")
        self.assertIsNone(A.match_transaction("999", by_name, ids))


class DriftTests(unittest.TestCase):
    MONTHS = ["2026-07", "2026-08", "2026-09"]

    def test_jump_without_purchase_lift_is_flagged(self) -> None:
        sessions = {"Paid Social": {"2026-08": 7000, "2026-09": 90000},
                    "Paid Search": {"2026-08": 8800, "2026-09": 9500}}
        purchases = {"Paid Social": {"2026-08": 3, "2026-09": 0}}
        flags = A.channel_jumps(sessions, purchases, self.MONTHS)
        self.assertEqual(len(flags), 1)
        self.assertIn("Paid Social", flags[0])

    def test_jump_with_matching_purchases_is_not_flagged(self) -> None:
        sessions = {"Email": {"2026-08": 3000, "2026-09": 12000}}
        purchases = {"Email": {"2026-08": 50, "2026-09": 210}}
        self.assertEqual(A.channel_jumps(sessions, purchases, self.MONTHS), [])

    def test_small_channels_are_ignored(self) -> None:
        sessions = {"Referral": {"2026-08": 300, "2026-09": 900}}
        self.assertEqual(A.channel_jumps(sessions, {}, self.MONTHS), [])

    def test_engagement_drop(self) -> None:
        rates = {"2025-12": 60.0, "2026-01": 40.0, "2026-02": 32.0}
        self.assertEqual(A.engagement_drops(rates, ["2025-12", "2026-01", "2026-02"]),
                         ["2026-01: engagement 60.0% -> 40.0%"])


class EmptyWarehouseTests(unittest.TestCase):
    def test_channel_series_with_no_months(self) -> None:
        self.assertEqual(A.channel_series(None, []), ({}, {}, {}))


class OnlineFilterTests(unittest.TestCase):
    def test_no_exclusions_by_default(self) -> None:
        sql = A._online_filter("o", ())
        self.assertIn("o.source IN ('web','checkout_next')", sql)
        self.assertNotIn("NOT IN", sql)

    def test_excluded_sources_are_quoted(self) -> None:
        sql = A._online_filter("o", ("123", "it's"))
        self.assertIn("o.source NOT IN ('123','it''s')", sql)

    def test_default_since_is_three_years_back(self) -> None:
        self.assertEqual(A.default_since(date(2026, 12, 21)), "2023-11")
        self.assertEqual(A.default_since(date(2027, 1, 5)), "2023-12")


if __name__ == "__main__":
    unittest.main()
