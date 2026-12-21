"""search_term_class_views.py: lookup table + classified views (in-memory DB)."""
from __future__ import annotations

import sqlite3
import unittest

import search_term_class_views as v


def _conn(with_google=True) -> sqlite3.Connection:
    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE amazon_ad_search_terms (account_id TEXT, date TEXT, campaign_id TEXT, "
              "ad_group_id TEXT, search_term TEXT, campaign_name TEXT, impressions INT, clicks INT, "
              "spend REAL, purchases INT, sales REAL, synced_at TEXT)")
    c.executemany("INSERT INTO amazon_ad_search_terms (date, search_term, impressions, clicks, "
                  "spend, purchases, sales) VALUES (?,?,?,?,?,?,?)", [
                      ("2026-12-01", "Acme Trail Shoes", 100, 10, 5.0, 4, 80.0),
                      ("2026-12-01", " rain jackets ", 200, 20, 10.0, 2, 30.0),
                      ("2026-12-01", "rivalco boots", 50, 5, 4.0, 1, 12.0),
                      ("2026-12-02", "rain jackets", 100, 10, 6.0, 1, 15.0)])
    if with_google:
        c.execute("CREATE TABLE google_search_terms (account_id TEXT, date TEXT, campaign_id TEXT, "
                  "campaign_name TEXT, ad_group_id TEXT, ad_group_name TEXT, search_term TEXT, "
                  "status TEXT, impressions INT, clicks INT, spend REAL, conversions REAL, "
                  "revenue REAL, synced_at TEXT)")
        c.execute("INSERT INTO google_search_terms (date, search_term, impressions, clicks, spend, "
                  "conversions, revenue) VALUES ('2026-12-01', 'northpeak tent', 10, 1, 2.0, 0, 0)")
    c.execute("CREATE TABLE sync_log (platform TEXT)")
    return c


class BuildTests(unittest.TestCase):
    def test_classes_and_views(self) -> None:
        c = _conn()
        stats = v.build(c)
        self.assertEqual(stats["terms"], 4)   # case/space variants collapse
        got = dict(c.execute("SELECT search_term, term_class FROM search_term_classes"))
        self.assertEqual(got["acme trail shoes"], "brand")
        self.assertEqual(got["rain jackets"], "non_brand")
        self.assertEqual(got["rivalco boots"], "competitor")
        self.assertEqual(got["northpeak tent"], "competitor")
        self.assertIn("search_term_class_daily", stats["views"])
        brands = dict(c.execute("SELECT search_term, competitor_brand FROM search_term_classes"))
        self.assertEqual(brands["rivalco boots"], "Rivalco")
        self.assertEqual(brands["northpeak tent"], "Northpeak")
        self.assertIsNone(brands["rain jackets"])
        self.assertEqual(c.execute(
            "SELECT competitor_brand FROM amazon_ad_search_terms_classified "
            "WHERE search_term = 'rivalco boots'").fetchone()[0], "Rivalco")
        rows = dict(((s, cl), sp) for s, cl, sp in c.execute(
            "SELECT source, term_class, SUM(spend) FROM search_term_class_daily GROUP BY 1, 2"))
        self.assertEqual(rows[("amazon_ads", "non_brand")], 16.0)
        self.assertEqual(rows[("google_ads", "competitor")], 2.0)
        # The classified view keeps every row of its source.
        self.assertEqual(c.execute("SELECT COUNT(*) FROM amazon_ad_search_terms_classified").fetchone()[0], 4)

    def test_missing_source_skips_its_views(self) -> None:
        c = _conn(with_google=False)
        stats = v.build(c)
        self.assertNotIn("google_search_terms_classified", stats["views"])
        self.assertIn("search_term_class_daily", stats["views"])

    def test_rebuild_replaces(self) -> None:
        c = _conn()
        v.build(c)
        c.execute("DELETE FROM amazon_ad_search_terms WHERE search_term LIKE '%rivalco%'")
        v.build(c)
        self.assertIsNone(c.execute(
            "SELECT 1 FROM search_term_classes WHERE search_term = 'rivalco boots'").fetchone())


if __name__ == "__main__":
    unittest.main()
