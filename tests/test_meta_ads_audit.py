"""meta_ads_audit.py pure checks. Hermetic: no network, no DB.

REAL is a template with two defects seen on a live account, which the audit
must catch: utm_source=FBIG (not a GA4 social source, so the traffic lands in
Paid Other) and tw_adid={{ad.id} (unbalanced braces, so Meta sends the literal
text instead of the ad id).
"""
from __future__ import annotations

import unittest
from datetime import date

import meta_ads_audit as maa

REAL = ("utm_source=FBIG&utm_medium=paid-social&utm_campaign={{campaign.name}}"
        "&utm_term={{adset.name}}&tw_source={{site_source_name}}&tw_adid={{ad.id}")
FIXED = ("utm_source=facebook&utm_medium=paid-social&utm_campaign={{campaign.name}}"
         "&utm_term={{adset.name}}&utm_content={{ad.name}}&tw_source={{site_source_name}}"
         "&tw_adid={{ad.id}}")
TW = ("tw_source", "tw_adid")          # an attribution tool's parameters, as META_REQUIRED_URL_PARAMS


class TemplateTests(unittest.TestCase):
    def test_real_template_flags_fbig_and_the_broken_brace(self) -> None:
        findings = maa.audit_template(REAL, TW)
        self.assertTrue(any("utm_source=FBIG" in f for f in findings), findings)
        self.assertTrue(any(f.startswith("tw_adid:") and "malformed" in f for f in findings), findings)
        self.assertEqual(len(findings), 2, findings)

    def test_corrected_template_is_clean(self) -> None:
        self.assertEqual(maa.audit_template(FIXED, TW), [])
        self.assertEqual(maa.audit_template(FIXED), [])

    def test_unknown_macro_and_missing_params(self) -> None:
        f = maa.audit_template("utm_source=facebook&utm_medium=cpc&x={{adgroup.name}}", TW)
        self.assertTrue(any("unknown macro {{adgroup.name}}" in x for x in f), f)
        self.assertIn("missing utm_campaign", f)
        self.assertIn("missing required parameter tw_source", f)
        self.assertIn("missing required parameter tw_adid", f)

    def test_extra_parameters_are_required_only_when_configured(self) -> None:
        f = maa.audit_template("utm_source=facebook&utm_medium=cpc&utm_campaign=x")
        self.assertEqual(f, [])

    def test_medium_that_ga4_wont_call_paid(self) -> None:
        f = maa.audit_template(FIXED.replace("paid-social", "social"))
        self.assertTrue(any("utm_medium=social" in x for x in f), f)

    def test_no_parameters_at_all(self) -> None:
        self.assertTrue(maa.audit_template("")[0].startswith("no URL parameters"))

    def test_placeholder_problems(self) -> None:
        self.assertEqual(maa.placeholder_problems("{{ad.id}}"), [])
        self.assertTrue(maa.placeholder_problems("{{ad.id}"))
        self.assertTrue(maa.placeholder_problems("{ad.id}}"))
        self.assertTrue(maa.placeholder_problems("{{ad_id}}"))

    def test_ga4_paid_social_classification(self) -> None:
        self.assertTrue(maa.ga4_classifies_as_paid_social("facebook", "paid-social"))
        self.assertTrue(maa.ga4_classifies_as_paid_social("ig", "cpc"))
        self.assertFalse(maa.ga4_classifies_as_paid_social("FBIG", "paid-social"))
        self.assertFalse(maa.ga4_classifies_as_paid_social("facebook", "social"))

    def test_tags_fall_back_to_the_creative_link(self) -> None:
        creative = {"object_story_spec": {"link_data": {
            "link": "https://shop.example/x?utm_source=facebook&utm_medium=paid"}}}
        self.assertEqual(maa.tags_from_creative(creative), "utm_source=facebook&utm_medium=paid")
        self.assertEqual(maa.tags_from_creative({"url_tags": "a=1"}), "a=1")


class ReconcileTests(unittest.TestCase):
    TODAY = date(2026, 12, 1)

    def test_settled_day_over_tolerance_is_flagged(self) -> None:
        rows = maa.reconcile({"2026-11-20": 100.0}, {"2026-11-20": 98.0}, today=self.TODAY)
        self.assertTrue(rows[0]["flag"])

    def test_recent_day_is_never_flagged(self) -> None:
        rows = maa.reconcile({"2026-11-30": 1234.56}, {"2026-11-30": 1234.13}, today=self.TODAY)
        self.assertFalse(rows[0]["settled"])
        self.assertFalse(rows[0]["flag"])

    def test_cent_level_match_passes_and_missing_side_counts_as_zero(self) -> None:
        rows = maa.reconcile({"2026-11-24": 456.78, "2026-11-25": 10.0},
                             {"2026-11-24": 456.78}, today=self.TODAY)
        self.assertFalse(rows[0]["flag"])
        self.assertTrue(rows[1]["flag"])        # TW shows nothing for a day Meta spent on

    def test_month_keys_are_always_settled(self) -> None:
        rows = maa.reconcile({"2026-11": 1.0}, {"2026-11": 1.0}, today=self.TODAY)
        self.assertTrue(rows[0]["settled"])

    def test_concentration(self) -> None:
        self.assertAlmostEqual(maa.concentration({"a": 50, "b": 30, "c": 20}, top=2), 0.8)
        self.assertEqual(maa.concentration({}), 0.0)


class DeliveryAttributionTests(unittest.TestCase):
    def test_purchase_action_takes_one_canonical_type(self) -> None:
        rows = [{"action_type": "purchase", "value": "5"},
                {"action_type": "omni_purchase", "value": "4"},
                {"action_type": "offsite_conversion.fb_pixel_purchase", "value": "3"}]
        self.assertEqual(maa.purchase_action(rows)["value"], "4")
        self.assertEqual(maa.purchase_action([{"action_type": "add_to_cart", "value": "9"}]), {})
        self.assertEqual(maa.purchase_action(None), {})

    def test_view_through_split(self) -> None:
        # a re-engagement campaign: most of its value is 1-day view
        row = {"spend": "1000.00", "action_values": [
            {"action_type": "omni_purchase", "value": "2400.00", "7d_click": "400.00", "1d_view": "2000.00"}]}
        x = maa.view_through_split(row)
        self.assertAlmostEqual(x["view_share"], 0.83, places=2)
        self.assertAlmostEqual(x["roas"], 2.40, places=2)
        self.assertAlmostEqual(x["click_roas"], 0.40, places=2)

    def test_view_through_split_with_nothing(self) -> None:
        x = maa.view_through_split({"spend": "0"})
        self.assertEqual((x["view_share"], x["roas"], x["click_roas"]), (0.0, 0.0, 0.0))

    def test_ended_but_active(self) -> None:
        camps = [{"name": "BFCM", "effective_status": "ACTIVE", "stop_time": "2026-11-30T23:59:00-0800"},
                 {"name": "evergreen", "effective_status": "ACTIVE"},
                 {"name": "future", "effective_status": "ACTIVE", "stop_time": "2026-12-31T23:59:00-0800"},
                 {"name": "paused", "effective_status": "PAUSED", "stop_time": "2026-01-01T00:00:00-0800"}]
        got = maa.ended_but_active(camps, "2026-12-03T12:00:00+00:00")
        self.assertEqual([c["name"] for c in got], ["BFCM"])
        # one minute before the stop time (07:59 UTC) it is still running
        self.assertEqual(maa.ended_but_active(camps[:1], "2026-12-01T07:58:00+00:00"), [])

    def test_advantage_audience_on_lists(self) -> None:
        adsets = [
            {"id": "1", "name": "retargeting adv on", "targeting": {
                "custom_audiences": [{"id": "a", "name": "60 Day STV"}],
                "targeting_automation": {"advantage_audience": 1}}},
            {"id": "2", "name": "retargeting adv off", "targeting": {
                "custom_audiences": [{"id": "a", "name": "60 Day STV"}],
                "targeting_automation": {"advantage_audience": 0}}},
            {"id": "3", "name": "broad prospecting", "targeting": {
                "excluded_custom_audiences": [{"id": "b"}],
                "targeting_automation": {"advantage_audience": 1}}},
            {"id": "4", "name": "flexible include", "targeting": {
                "flexible_spec": [{"custom_audiences": [{"id": "c", "name": "Engagers"}]}],
                "targeting_automation": {"advantage_audience": 1}}},
        ]
        got = maa.advantage_audience_on_lists(adsets)
        self.assertEqual([g["id"] for g in got], ["1", "4"])
        self.assertEqual(got[1]["includes"], ["Engagers"])

    def test_attribution_ratio(self) -> None:
        self.assertAlmostEqual(maa.attribution_ratio(20000.0, 11340.0), 0.567, places=3)
        self.assertIsNone(maa.attribution_ratio(0.0, 10.0))


if __name__ == "__main__":
    unittest.main()
