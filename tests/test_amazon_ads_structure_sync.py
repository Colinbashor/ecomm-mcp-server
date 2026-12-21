"""Hermetic tests for amazon_ads_structure_sync.py: row builders, paging, recommendation
expressions, and a full snapshot against a fake API (no network, in-memory SQLite)."""
from __future__ import annotations

import json
import os
import sqlite3
import unittest

import amazon_ads_structure_sync as st


class Resp:
    def __init__(self, code, payload):
        self.status_code, self._p, self.text = code, payload, json.dumps(payload)

    def json(self):
        return self._p


class RowTests(unittest.TestCase):
    def test_sp_campaign_placements_default_to_zero(self) -> None:
        c = {"campaignId": "1", "name": "A", "state": "ENABLED", "targetingType": "AUTO",
             "budget": {"budget": 50, "budgetType": "DAILY"},
             "dynamicBidding": {"strategy": "LEGACY_FOR_SALES",
                                "placementBidding": [{"placement": "PLACEMENT_TOP", "percentage": 40}]}}
        r = st.campaign_row("SP", c, "a", "2026-12-21", "s")
        self.assertEqual(r[2:13], ("SP", "1", "A", "ENABLED", "AUTO", 50.0, "DAILY", "LEGACY_FOR_SALES", 40.0, 0.0, 0.0))

    def test_sb_campaign_uses_v4_bidding_block(self) -> None:
        c = {"campaignId": "2", "state": "ENABLED", "budget": 11.5, "budgetType": "DAILY",
             "bidding": {"bidOptimization": True, "bidOptimizationStrategy": "MAXIMIZE_IMMEDIATE_SALES",
                         "bidAdjustmentsByPlacement": [{"placement": "DETAIL_PAGE", "percentage": -20}]}}
        r = st.campaign_row("SB", c, "a", "d", "s")
        self.assertEqual(r[7], 11.5)
        self.assertEqual(r[9], "MAXIMIZE_IMMEDIATE_SALES")
        self.assertEqual(r[12], -20.0)
        self.assertIsNone(r[10])  # no top-of-search adjustment given -> NULL, not 0

    def test_sd_lower_case_values_are_upper_cased(self) -> None:
        r = st.campaign_row("SD", {"campaignId": 3, "state": "paused", "costType": "cpc",
                                   "budget": 100.0, "budgetType": "daily", "tactic": "T00020"}, "a", "d", "s")
        self.assertEqual((r[3], r[5], r[6], r[8], r[9]), ("3", "PAUSED", "T00020", "DAILY", "CPC"))

    def test_target_rows(self) -> None:
        k = st.target_row("SP", "keyword", {"keywordId": "9", "campaignId": "1", "adGroupId": "2",
                                            "keywordText": "acme boots", "matchType": "EXACT", "state": "ENABLED",
                                            "bid": 1.1}, "a", "d", "s")
        self.assertEqual(k[3:11], ("keyword", "9", "1", "2", "acme boots", "EXACT", "ENABLED", 1.1))
        t = st.target_row("SD", "target", {"targetId": 5, "expression": [{"type": "asinSameAs", "value": "B1"}],
                                           "expressionType": "manual", "state": "enabled"}, "a", "d", "s")
        self.assertEqual((t[7], t[8], t[9], t[10]), ("asinSameAs=B1", "MANUAL", "ENABLED", None))

    def test_negative_and_portfolio_rows(self) -> None:
        n = st.negative_row("SP", "campaign", "keyword", {"keywordId": "4", "campaignId": "1",
                                                          "keywordText": "acme", "matchType": "NEGATIVE_EXACT",
                                                          "state": "ENABLED"}, "a", "d", "s")
        self.assertEqual(n[2:11], ("SP", "campaign", "keyword", "4", "1", None, "acme", "NEGATIVE_EXACT", "ENABLED"))
        p = st.portfolio_row({"portfolioId": "7", "name": "Brand", "state": "ENABLED", "inBudget": True,
                              "budget": {"policy": "NO_CAP"}}, "a", "d", "s")
        self.assertEqual(p[2:8], ("7", "Brand", "ENABLED", "NO_CAP", None, 1))

    def test_budget_rec_row(self) -> None:
        r = st.budget_rec_row({"campaignId": "1", "suggestedBudget": 40.0, "sevenDaysMissedOpportunities": {
            "startDate": "20261206", "endDate": "20261212", "percentTimeInBudget": 0.85,
            "estimatedMissedSalesLower": 10, "estimatedMissedSalesUpper": 30}}, "a", "d", "s")
        self.assertEqual(r[2:7], ("1", 40.0, "20261206", "20261212", 0.85))
        self.assertEqual(r[11:13], (10.0, 30.0))

    def test_rec_expression_mapping(self) -> None:
        self.assertEqual(st.rec_expression("keyword", {"matchType": "EXACT", "keywordText": "acme"}),
                         {"type": "KEYWORD_EXACT_MATCH", "value": "acme"})
        self.assertIsNone(st.rec_expression("keyword", {"matchType": "BROAD", "keywordText": "(_targeting_auto_)"}))
        self.assertEqual(st.rec_expression("target", {"expression": [{"type": "QUERY_HIGH_REL_MATCHES"}]}),
                         {"type": "CLOSE_MATCH"})
        self.assertEqual(st.rec_expression("target", {"expression": [{"type": "ASIN_SAME_AS", "value": "B1"}]}),
                         {"type": "PAT_ASIN", "value": "B1"})
        self.assertIsNone(st.rec_expression("target", {"expression": [{"type": "ASIN_BRAND_SAME_AS", "value": "x"}]}))

    def test_bid_rec_rows_sort_low_median_high_and_carry_current_bid(self) -> None:
        resp = {"bidRecommendations": [{"theme": "CONVERSION_OPPORTUNITIES",
                "bidRecommendationsForTargetingExpressions": [{
                    "targetingExpression": {"type": "KEYWORD_EXACT_MATCH", "value": "acme"},
                    "bidValues": [{"suggestedBid": 1.5}, {"suggestedBid": 0.9}, {"suggestedBid": 1.2}]}]}]}
        rows = st.bid_rec_rows(resp, "1", "2", {("KEYWORD_EXACT_MATCH", "acme"): 1.0}, "a", "d", "s")
        self.assertEqual(rows[0][4:11], ("KEYWORD_EXACT_MATCH", "acme", "CONVERSION_OPPORTUNITIES", 0.9, 1.2, 1.5, 1.0))

    def test_inserts_name_their_columns(self) -> None:
        for t in st.COLS:
            self.assertIn(f"INSERT OR REPLACE INTO {t} (account_id, snapshot_date", st.insert_sql(t))


class FakeAds:
    """Routes list calls; v3 POST lists page once via nextToken."""

    def __init__(self):
        self.calls = []

    def __call__(self, method, url, headers=None, json=None, params=None):
        path = url.split("https://h", 1)[1]
        self.calls.append((method, path, json, params))
        if path == "/sp/campaigns/list":
            if not (json or {}).get("nextToken"):
                return Resp(200, {"campaigns": [{"campaignId": "1", "state": "ENABLED", "name": "A"}], "nextToken": "t"})
            return Resp(200, {"campaigns": [{"campaignId": "2", "state": "ARCHIVED"}]})
        if path == "/sp/keywords/list":
            return Resp(200, {"keywords": [{"keywordId": "9", "campaignId": "1", "adGroupId": "g",
                                            "keywordText": "acme", "matchType": "EXACT", "state": "ENABLED", "bid": 1.0}]})
        if path.endswith("/list"):
            return Resp(200, {})
        if path == "/sp/budgetRules":
            return Resp(200, {"budgetRulesForAdvertiserResponse": []})
        if path == "/sp/campaigns/budgetRecommendations":
            return Resp(200, {"budgetRecommendationsSuccessResults": [{"campaignId": "1", "suggestedBudget": 9}]})
        if path == "/sp/targets/bid/recommendations":
            return Resp(200, {"bidRecommendations": []})
        if method == "GET":
            return Resp(200, [])
        return Resp(404, {})


class SnapshotTests(unittest.TestCase):
    def test_full_snapshot_against_fake_api(self) -> None:
        os.environ["AMAZON_ADS_CLIENT_ID"] = "c"
        conn = sqlite3.connect(":memory:")
        st.ensure_schema(conn)
        fake = FakeAds()
        api = st.AdsClient("https://h", "acct", request=fake, sleep=lambda s: None)
        api.token = "tok"
        n, fails = st.snapshot_structure(conn, api, "acct", "2026-12-21", "s")
        self.assertEqual(fails, [])
        self.assertEqual(n, 3)  # 2 campaigns (paged) + 1 keyword
        st.snapshot_budget_recs(conn, api, "acct", "2026-12-21", "s")
        self.assertEqual(conn.execute("SELECT suggested_budget FROM amazon_ads_budget_recs_snapshot").fetchone()[0], 9.0)
        st.snapshot_bid_recs(conn, api, "acct", "2026-12-21", "s")
        bid_call = [c for c in fake.calls if c[1] == "/sp/targets/bid/recommendations"][0]
        self.assertEqual(bid_call[2]["targetingExpressions"], [{"type": "KEYWORD_EXACT_MATCH", "value": "acme"}])
        # live children are filtered by state; campaigns are not
        kw = [c for c in fake.calls if c[1] == "/sp/keywords/list"][0]
        self.assertEqual(kw[2]["stateFilter"], {"include": ["ENABLED", "PAUSED"]})
        camp = [c for c in fake.calls if c[1] == "/sp/campaigns/list"][0]
        self.assertNotIn("stateFilter", camp[2])
        # SB negatives have no paused state: Amazon 400s on "enabled,paused"
        sb_neg = [c for c in fake.calls if c[1] == "/sb/negativeKeywords"][0]
        self.assertEqual(sb_neg[3]["stateFilter"], "enabled")
        sb_kw = [c for c in fake.calls if c[1] == "/sb/keywords"][0]
        self.assertEqual(sb_kw[3]["stateFilter"], "enabled,paused")

    def test_one_failing_surface_is_reported_not_fatal(self) -> None:
        os.environ["AMAZON_ADS_CLIENT_ID"] = "c"
        conn = sqlite3.connect(":memory:")
        st.ensure_schema(conn)

        def req(method, url, **kw):
            if "/sd/" in url:
                return Resp(403, {"code": "UNAUTHORIZED"})
            return FakeAds()(method, url, **kw)
        api = st.AdsClient("https://h", "acct", request=req, sleep=lambda s: None)
        api.token = "tok"
        n, fails = st.snapshot_structure(conn, api, "acct", "d", "s")
        self.assertGreater(n, 0)
        self.assertEqual(len([f for f in fails if f.startswith("sd ")]), 4)


if __name__ == "__main__":
    unittest.main()
