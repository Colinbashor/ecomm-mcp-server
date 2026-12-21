"""Hermetic tests for warehouse/connectors/amazon_ads.py sync(): long ranges
are split into <=31-day report requests (Amazon refuses longer ones), and one
failing ad product or window does not drop the rest."""
from __future__ import annotations

import os
import unittest
from datetime import date
from unittest.mock import patch

from warehouse.connectors import amazon_ads


class ChunksTests(unittest.TestCase):
    def test_35_day_range_is_split_into_two(self) -> None:
        chunks = list(amazon_ads.chunks("2026-11-12", "2026-12-17"))
        self.assertEqual(chunks, [("2026-11-12", "2026-12-12"), ("2026-12-13", "2026-12-17")])

    def test_no_chunk_exceeds_31_days_and_they_tile_the_range(self) -> None:
        chunks = list(amazon_ads.chunks("2026-01-01", "2026-04-15"))
        self.assertEqual(chunks[0][0], "2026-01-01")
        self.assertEqual(chunks[-1][1], "2026-04-15")
        for (lo, hi), nxt in zip(chunks, chunks[1:] + [None]):
            self.assertLessEqual((date.fromisoformat(hi) - date.fromisoformat(lo)).days, 30)
            if nxt:
                self.assertEqual((date.fromisoformat(nxt[0]) - date.fromisoformat(hi)).days, 1)

    def test_single_day(self) -> None:
        self.assertEqual(list(amazon_ads.chunks("2026-12-01", "2026-12-01")),
                         [("2026-12-01", "2026-12-01")])


class SyncTests(unittest.TestCase):
    def setUp(self) -> None:
        p = patch.dict(os.environ, {"AMAZON_ADS_CLIENT_ID": "c", "AMAZON_ADS_PROFILE_ID": "p"})
        p.start()
        self.addCleanup(p.stop)
        t = patch.object(amazon_ads, "_access_token", return_value="tok")
        t.start()
        self.addCleanup(t.stop)

    def test_each_window_and_product_is_requested(self) -> None:
        calls = []

        def fake(host, headers, lo, hi, product, *rest):
            calls.append((lo, hi, product))
            return [{"date": lo}]

        with patch.object(amazon_ads, "_pull_report", side_effect=fake):
            rows = amazon_ads.sync("2026-11-12", "2026-12-17")
        self.assertEqual(len(calls), 6)          # 2 windows x 3 ad products
        self.assertEqual(len(rows), 6)
        self.assertEqual({c[:2] for c in calls},
                         {("2026-11-12", "2026-12-12"), ("2026-12-13", "2026-12-17")})

    def test_one_failure_keeps_the_rest(self) -> None:
        def fake(host, headers, lo, hi, product, *rest):
            if product == "SPONSORED_BRANDS" and lo == "2026-11-12":
                raise RuntimeError("400 retention")
            return [{"date": lo}]

        with patch.object(amazon_ads, "_pull_report", side_effect=fake):
            rows = amazon_ads.sync("2026-11-12", "2026-12-17")
        self.assertEqual(len(rows), 5)

    def test_all_failed_raises(self) -> None:
        with patch.object(amazon_ads, "_pull_report", side_effect=RuntimeError("403")):
            with self.assertRaises(RuntimeError):
                amazon_ads.sync("2026-12-01", "2026-12-02")


if __name__ == "__main__":
    unittest.main()
