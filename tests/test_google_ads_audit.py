"""google_ads_audit.py pure checks. Hermetic: no network, no DB.

Fixtures mirror a typical live account: an attribution tool's tracking
template on the account and every campaign, auto-tagging on, no final URL
suffix, one counted purchase action (the Shopify Google & YouTube app), a
takeover-era foreign-script page-view action still counted, and the
warehouse's API user holding Standard instead of Read-only access.
"""
from __future__ import annotations

import re
import unittest
from datetime import date
from pathlib import Path

import google_ads_audit as gaa

TW_TEMPLATE = "{lpurl}?tw_source=google&tw_adid={creative}&tw_campaign={campaignid}&tw_kwdid={targetid}"
BRAND = re.compile(r"\bacme\b|acme ?outdoors", re.I)
DOMAINS = frozenset({"acme.example", "agency.example"})


def action(name, category="PURCHASE", counted=False, **kw):
    a = {"id": "1", "name": name, "type": "WEBPAGE", "category": category, "origin": "WEBSITE",
         "primary_for_goal": counted, "include_in_conversions": counted,
         "counting_type": "MANY_PER_CLICK", "default_value": 0.0, "always_use_default_value": False,
         "attribution_model": "GOOGLE_SEARCH_ATTRIBUTION_DATA_DRIVEN", "lookback_days": 30}
    a.update(kw)
    return a


def campaign(name, channel="SEARCH", **kw):
    c = {"id": "1", "name": name, "channel": channel, "primary_status": "ELIGIBLE", "budget": 100.0,
         "cost": 1000.0, "clicks": 100, "conversions": 10.0, "conv_value": 3000.0,
         "impression_share": 0.5, "lost_budget": 0.0, "lost_rank": 0.0,
         "tracking_url_template": TW_TEMPLATE, "final_url_suffix": "", "custom_params": []}
    c.update(kw)
    return c


class TemplateTests(unittest.TestCase):
    def test_attribution_tool_template_is_clean(self) -> None:
        self.assertEqual(gaa.template_problems(TW_TEMPLATE), [])

    def test_missing_lpurl_unknown_param_and_braces(self) -> None:
        self.assertTrue(any("{lpurl}" in p for p in gaa.template_problems("https://x.com/?a={creative}")))
        self.assertTrue(any("{adgroupname_x}" in p for p in
                            gaa.template_problems("{lpurl}?a={adgroupname_x}")))
        self.assertTrue(any("unbalanced" in p for p in gaa.template_problems("{lpurl}?a={creative")))

    def test_custom_parameter_must_be_defined(self) -> None:
        t = "{lpurl}?utm_campaign={_campaign}"
        self.assertTrue(gaa.template_problems(t))
        self.assertEqual(gaa.template_problems(t, custom_params=frozenset({"campaign"})), [])

    def test_suffix_needs_no_lpurl(self) -> None:
        self.assertEqual(gaa.template_problems("utm_source=google&utm_medium=cpc", needs_lpurl=False), [])

    def test_ga4_channel_for_utm(self) -> None:
        self.assertEqual(gaa.ga4_channel_for_utm("google", "cpc"), "Paid Search")
        self.assertEqual(gaa.ga4_channel_for_utm("youtube", "paid-video"), "Paid Video")
        self.assertEqual(gaa.ga4_channel_for_utm("adwords", "cpc"), "Paid Other")
        self.assertEqual(gaa.ga4_channel_for_utm("google", "organic"), "not paid")
        self.assertEqual(gaa.query_params("{lpurl}?a=1&b=2"), {"a": "1", "b": "2"})


class TrackingFindingTests(unittest.TestCase):
    CUST = {"auto_tagging_enabled": True, "tracking_url_template": TW_TEMPLATE, "final_url_suffix": ""}

    def test_typical_setup_only_flags_missing_utms(self) -> None:
        f = gaa.tracking_findings(self.CUST, [campaign("ACME_A")], [])
        self.assertEqual([x.severity for x in f], ["LOW"])
        self.assertIn("No final URL suffix", f[0].title)

    def test_auto_tagging_off_is_critical(self) -> None:
        f = gaa.tracking_findings({**self.CUST, "auto_tagging_enabled": False}, [], [])
        self.assertEqual(f[0].severity, "CRITICAL")

    def test_bad_suffix_and_hard_coded_gclid(self) -> None:
        f = gaa.tracking_findings({**self.CUST, "final_url_suffix": "utm_source=adwords&utm_medium=cpc"},
                                  [], [{"id": "9", "campaign": "X", "final_urls": ["https://g.com/?gclid=abc"]}])
        titles = " | ".join(x.title for x in f)
        self.assertIn("don't map to a Google paid channel", titles)
        self.assertIn("hard-coded", titles)


class ConversionFindingTests(unittest.TestCase):
    def test_typical_live_setup(self) -> None:
        acts = [action("Google Shopping App Purchase", counted=True),
                action("Purchase - attribution tool"), action("Acme - GA4 (web) purchase"),
                action("Lead form - Submit", "SUBMIT_LEAD_FORM", counted=True, default_value=1.0)]
        f = gaa.conversion_findings(acts, {"Lead form - Submit": {"conversions": 0}})
        sev = {x.title: x.severity for x in f}
        self.assertFalse(any("can count twice" in t for t in sev))
        self.assertEqual(next(s for t, s in sev.items() if "non-purchase" in t), "LOW")

    def test_two_counted_purchases_double_count(self) -> None:
        f = gaa.conversion_findings([action("A", counted=True), action("B", counted=True)])
        self.assertTrue(any(x.severity == "HIGH" and "count twice" in x.title for x in f))

    def test_no_counted_purchase_is_critical(self) -> None:
        f = gaa.conversion_findings([action("A"), action("PV", "PAGE_VIEW", counted=True)])
        self.assertEqual(f[0].severity, "CRITICAL")

    def test_non_purchase_with_activity_is_medium(self) -> None:
        f = gaa.conversion_findings([action("A", counted=True), action("PV", "PAGE_VIEW", counted=True)],
                                    {"PV": {"conversions": 40}})
        self.assertTrue(any(x.severity == "MEDIUM" and "non-purchase" in x.title for x in f))

    def test_fixed_value_and_one_per_click(self) -> None:
        f = gaa.conversion_findings([action("A", counted=True, always_use_default_value=True,
                                            default_value=1.0, counting_type="ONE_PER_CLICK")])
        titles = " | ".join(x.title for x in f)
        self.assertIn("fixed value", titles)
        self.assertIn("one per click", titles)


class ReconcileTests(unittest.TestCase):
    TODAY = date(2026, 12, 3)

    def test_flags_settled_gap_only(self) -> None:
        rows = gaa.reconcile({"2026-11-20": 100.0, "2026-12-02": 439.44},
                             {"2026-11-20": 95.0}, today=self.TODAY)
        self.assertTrue(rows[0]["flag"])
        self.assertFalse(rows[1]["flag"])                 # TW hasn't landed yesterday yet

    def test_cent_level_month_match(self) -> None:
        rows = gaa.reconcile({"2026-11": 12345.67}, {"2026-11": 12345.73}, today=self.TODAY)
        self.assertFalse(rows[0]["flag"])


class SearchTermTests(unittest.TestCase):
    TERMS = [{"search_term": "acme trail shoe", "spend": 90.0, "conversions": 5, "revenue": 300.0, "clicks": 50},
             {"search_term": "acme outdoors", "spend": 10.0, "conversions": 0, "revenue": 0.0, "clicks": 4},
             {"search_term": "trail running shoes", "spend": 73.17, "conversions": 0, "revenue": 0.0, "clicks": 80},
             {"search_term": "acmes burger", "spend": 2.0, "conversions": 0, "revenue": 0.0, "clicks": 1}]

    def test_brand_split(self) -> None:
        s = gaa.brand_split(self.TERMS, BRAND)
        self.assertAlmostEqual(s["brand"]["spend"], 100.0)
        self.assertAlmostEqual(s["non_brand"]["spend"], 75.17)   # 'acmes' is not \bacme\b

    def test_brand_campaign_naming(self) -> None:
        self.assertTrue(gaa.is_brand_campaign("ACME_2025_SEM_BRD_SHOES", BRAND))
        self.assertTrue(gaa.is_brand_campaign("ACME_2025_SEM_TRADEMARK", BRAND))
        self.assertTrue(gaa.is_brand_campaign("Search - Brand", None))
        self.assertTrue(gaa.is_brand_campaign("acme outdoors exact", BRAND))
        self.assertFalse(gaa.is_brand_campaign("ACME_2026_SEM_NBD_ACTIVITYBASED", BRAND))
        self.assertFalse(gaa.is_brand_campaign("Search - Non-Brand", BRAND))
        self.assertFalse(gaa.is_brand_campaign("ACME_2026_SHO_LOW_ALL-PRODUCTS", None))

    def test_no_brand_regex_means_everything_is_non_brand(self) -> None:
        s = gaa.brand_split(self.TERMS, None)
        self.assertEqual(s["brand_share"], 0.0)
        self.assertAlmostEqual(s["non_brand"]["spend"], 175.17)

    def test_wasted_terms(self) -> None:
        big, zero = gaa.wasted_terms(self.TERMS, 25)
        self.assertEqual([t["search_term"] for t in big], ["trail running shoes"])
        self.assertAlmostEqual(zero, 85.17)


class TrendTests(unittest.TestCase):
    def test_trend_and_concentration(self) -> None:
        today = date(2026, 12, 3)
        daily = [{"date": "2026-11-20", "campaign": "A", "spend": 100, "conversions": 2, "revenue": 300},
                 {"date": "2026-10-10", "campaign": "A", "spend": 100, "conversions": 4, "revenue": 500},
                 {"date": "2026-11-21", "campaign": "B", "spend": 50, "conversions": 0, "revenue": 0}]
        rows = {r["campaign"]: r for r in gaa.trend(daily, today, 30)}
        self.assertAlmostEqual(rows["A"]["cur"]["roas"], 3.0)
        self.assertAlmostEqual(rows["A"]["prev"]["roas"], 5.0)
        self.assertAlmostEqual(rows["TOTAL"]["cur"]["spend"], 150)
        self.assertIsNone(rows["B"]["cur"]["cpa"])
        self.assertAlmostEqual(gaa.pct_change(3.0, 5.0), -0.4)
        self.assertAlmostEqual(gaa.concentration({"a": 60, "b": 30, "c": 10}, top=2), 0.9)


class TripleWhaleVerifyTests(unittest.TestCase):
    def test_rows_and_ratio(self) -> None:
        # brand search: Google slightly under TW last-click; PMax claims ~1.8x TW
        google = {"TM": {"spend": 1000.0, "revenue": 3500.0}, "PMAX": {"spend": 3000.0, "revenue": 7200.0},
                  "NOTW": {"spend": 50.0, "revenue": 0.0}}
        tw = {"TM": {"Last Click": {"revenue": 3600.0, "orders": 100, "new": 30},
                     "First Click": {"revenue": 2400.0, "orders": 80, "new": 35}},
              "PMAX": {"Last Click": {"revenue": 3960.0, "orders": 41, "new": 25}}}
        rows = {r["campaign"]: r for r in gaa.tw_verify(google, tw)}
        self.assertAlmostEqual(rows["TM"]["tw_roas"]["Last Click"], 3.6, places=2)
        self.assertAlmostEqual(rows["TM"]["new_share"], 30 / 100)
        self.assertLess(rows["TM"]["ratio"], 1.0)
        self.assertGreater(rows["PMAX"]["ratio"], 1.8)
        self.assertIsNone(rows["NOTW"]["ratio"])


class StructureFindingTests(unittest.TestCase):
    def test_budget_limited_brand_search_is_high(self) -> None:
        c = campaign("ACME_SEM_BRD_TRADEMARK", cost=5000.0, conv_value=18000.0,
                     lost_budget=0.36, lost_rank=0.35, impression_share=0.29)
        f = gaa.structure_findings([c], [], [], [], {}, BRAND)
        self.assertEqual(f[0].severity, "HIGH")
        self.assertIn("competitors", f[0].fix)

    def test_low_roas_budget_limited_is_medium_and_pmax_ignored(self) -> None:
        f = gaa.structure_findings([campaign("ACME_SHO", "SHOPPING", conv_value=1380.0, lost_budget=0.51),
                                    campaign("ACME_MAX", "PERFORMANCE_MAX", lost_budget=0.9)],
                                   [], [], [], {}, BRAND)
        self.assertEqual([x.severity for x in f], ["MEDIUM"])

    def test_ads_assets_products(self) -> None:
        ads = [{"id": "1", "campaign": "S", "type": "RESPONSIVE_SEARCH_AD", "ad_strength": "POOR",
                "approval_status": "DISAPPROVED"}]
        groups = [{"campaign": "P", "name": "G", "ad_strength": "AVERAGE", "primary_status": "ELIGIBLE"}]
        prods = [{"item_id": "a", "title": "Shoe", "status": "NOT_ELIGIBLE", "issues": ["image_unwanted_overlays"]},
                 {"item_id": "b", "title": "Sock", "status": "ELIGIBLE", "issues": []}]
        f = gaa.structure_findings([], groups, ads, prods, {"a": 12.0}, BRAND)
        titles = {x.title: x.severity for x in f}
        self.assertEqual(titles["1 enabled ad(s) disapproved"], "HIGH")
        self.assertEqual(titles["1 of 1 enabled RSAs have Poor/Average ad strength"], "MEDIUM")
        self.assertEqual(titles["1 of 2 products can't serve in Shopping/PMax"], "MEDIUM")
        self.assertIn("1 PMax asset group(s) weak or not eligible", titles)

    def test_zero_conversion_video_is_low(self) -> None:
        f = gaa.structure_findings([campaign("ACME_VID", "VIDEO", cost=2000.0, conversions=0, conv_value=0)],
                                   [], [], [], {}, BRAND)
        self.assertEqual([(x.severity, "0 conversions" in x.title) for x in f], [("LOW", True)])


class SecurityTests(unittest.TestCase):
    USERS = [{"email": "owner@acme.example", "role": "ADMIN", "created": "2024", "inviter": ""},
             {"email": "warehouse-reader@x.iam.gserviceaccount.com", "role": "STANDARD",
              "created": "2026-12-03", "inviter": ""}]

    def test_api_identity_above_read_only(self) -> None:
        f = gaa.access_findings(self.USERS, "warehouse-reader@x.iam.gserviceaccount.com", DOMAINS)
        self.assertEqual([x.severity for x in f], ["HIGH"])
        self.assertIn("STANDARD access", f[0].title)

    def test_standard_is_allowed_for_api_changes_but_not_admin(self) -> None:
        me = "warehouse-reader@x.iam.gserviceaccount.com"
        self.assertEqual(gaa.access_findings(self.USERS, me, DOMAINS, gaa.API_ROLES_OK), [])
        admin = [{**u, "role": "ADMIN"} if u["email"] == me else u for u in self.USERS]
        self.assertEqual(len(gaa.access_findings(admin, me, DOMAINS, gaa.API_ROLES_OK)), 1)

    def test_outsider_with_write_access(self) -> None:
        users = self.USERS + [{"email": "x@evil.example", "role": "ADMIN", "created": "2026-03-03", "inviter": ""}]
        f = gaa.access_findings(users, None, DOMAINS)
        self.assertTrue(any("outside the allowed domains" in x.title and "evil.example" in x.evidence for x in f))

    def test_no_allowed_domains_skips_the_outsider_check(self) -> None:
        users = self.USERS + [{"email": "x@evil.example", "role": "ADMIN", "created": "2026-03-03", "inviter": ""}]
        self.assertEqual(gaa.access_findings(users, None, frozenset()), [])

    def test_takeover_residue(self) -> None:
        acts = [action("Просмотр страницы", "PAGE_VIEW", counted=True), action("Purchase")]
        short = [{"id": "1", "name": "ZZQ-TEST-CAMPAIGN", "first": "2026-03-03", "last": "2026-03-03",
                  "spend": 7.12}]
        f = gaa.hijack_findings(acts, short)
        self.assertEqual([x.severity for x in f], ["HIGH", "MEDIUM"])
        self.assertIn("Просмотр страницы", f[0].evidence)
        self.assertEqual(gaa.hijack_findings([action("Café purchase")], []), [])   # Latin-1 is fine
        self.assertIn("outside the ACME_ naming scheme", gaa.hijack_findings([], short, "ACME_")[0].title)


class ReadOnlyTests(unittest.TestCase):
    SRC = Path(gaa.__file__).read_text(encoding="utf-8")

    def test_gaql_refuses_anything_but_select(self) -> None:
        with self.assertRaises(ValueError):
            gaa._gaql(object(), "1", "mutate campaign")

    def test_every_query_is_a_select(self) -> None:
        for k, q in gaa.Q.items():
            self.assertTrue(q.lstrip().upper().startswith("SELECT"), k)

    def test_only_the_search_service_and_no_mutate_module(self) -> None:
        self.assertEqual(set(re.findall(r'get_service\("(\w+)"\)', self.SRC)), {"GoogleAdsService"})
        self.assertNotIn("import google_ads_mutate", self.SRC)
        self.assertNotRegex(self.SRC, r"\.mutate\w*\(")
        self.assertIn("db.connect_readonly()", self.SRC)        # mode=ro
        self.assertNotIn("db.connect()", self.SRC)


class NoTripleWhaleTests(unittest.TestCase):
    """Without tw_* tables the audit runs and reports no spend gap against nothing."""

    def test_warehouse_without_tw_tables(self) -> None:
        import sqlite3
        conn = sqlite3.connect(":memory:")
        conn.executescript("""
            CREATE TABLE ad_metrics (platform, date, campaign_id, campaign_name, campaign_type,
                                     spend, conversions, revenue);
            CREATE TABLE ga_metrics (date, channel, purchases, revenue);
            CREATE TABLE orders (platform, source, order_id, order_date, total);
            CREATE TABLE google_search_terms (date, search_term, campaign_name, spend, clicks,
                                              conversions, revenue);
            CREATE TABLE google_conversion_actions_daily (date, conversion_action, conversions,
                                                          conversions_value, all_conversions);
            CREATE TABLE google_shopping_products (date, product_item_id, spend);
            INSERT INTO ad_metrics VALUES ('google', '2026-11-20', '1', 'ACME_A', 'SEARCH', 100, 2, 300);
        """)
        today = date(2026, 12, 3)
        w = gaa._warehouse(conn, today, "ACME_")
        self.assertFalse(w["has_tw"])
        f = gaa.warehouse_findings(w, today, None, 25.0)
        self.assertFalse(any(x.area == "Reconciliation" and "Triple Whale" in x.title for x in f))
        report = gaa.render(today, f, None, w, None)
        self.assertNotIn("Triple Whale", report)
        self.assertIn("No brand regex set", report)


if __name__ == "__main__":
    unittest.main()
