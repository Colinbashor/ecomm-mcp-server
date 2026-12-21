"""Hermetic tests for warehouse/vendor_agreements.py.

Never reads the real vendor_agreements.json (Amazon confidential, gitignored):
every test uses the committed example or an inline dict. Pins: the example
parses; the real file is gitignored; validation rejects the mistakes that
would silently skew a deduction estimate (fraction typed as percent, wrong
basis for the kind, missing ASINs); term coverage with and without assumed
auto-renewal; rate sums per basis and vendor code.
"""
from __future__ import annotations

import copy
import json
import subprocess
import unittest
from datetime import date
from pathlib import Path

from warehouse import vendor_agreements as va

ROOT = Path(__file__).resolve().parent.parent


def doc() -> dict:
    return {"agreements": [
        {"id": "A1", "kind": "accrual", "title": "co-op", "rate_pct": 7.0,
         "basis": "net_receipts_cost", "start": "2026-02-01", "end": "2027-01-31",
         "auto_renew": True, "settlement": "deduct_from_payment", "cadence": "monthly",
         "vendor_codes": ["V1", "V2"]},
        {"id": "A2", "kind": "accrual", "title": "damage", "rate_pct": 2.0,
         "basis": "net_receipts_cost", "start": "2026-03-01", "end": "2027-02-28",
         "auto_renew": True, "settlement": "deduct_from_payment", "cadence": "monthly",
         "vendor_codes": ["V1", "V2", "V3"]},
        {"id": "A3", "kind": "accrual", "title": "freight", "rate_pct": 3.0,
         "basis": "total_receipts_cost", "start": "2026-02-01", "end": "2027-01-31",
         "auto_renew": True, "settlement": "deduct_from_payment", "cadence": "monthly",
         "vendor_codes": ["V2"]},
        {"id": "C1", "kind": "margin_guarantee", "title": "cost support",
         "guaranteed_net_ppm_pct": 30.0, "basis": "net_ppm", "start": "2026-05-01",
         "end": "2026-07-31", "auto_renew": False, "settlement": "deduct_from_payment",
         "cadence": "quarterly", "vendor_codes": ["V1"], "asins": ["B0001"]},
    ]}


class ExampleAndIgnoreTests(unittest.TestCase):
    def test_example_parses_and_covers_every_kind(self):
        agreements = va.load(va.EXAMPLE_PATH)
        self.assertEqual({a.kind for a in agreements}, set(va.KINDS))
        self.assertTrue(all(a.id.startswith("EXAMPLE") for a in agreements))

    def test_real_file_is_gitignored(self):
        lines = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
        self.assertIn("vendor_agreements.json", [ln.strip() for ln in lines])

    def test_real_file_is_not_tracked(self):
        try:
            out = subprocess.run(["git", "ls-files", "vendor_agreements.json"], cwd=ROOT,
                                 capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.TimeoutExpired):
            self.skipTest("git not available")
        if out.returncode != 0:
            self.skipTest("not a git checkout")
        self.assertEqual(out.stdout.strip(), "")

    def test_missing_file(self):
        missing = ROOT / "no_such_agreements.json"
        self.assertEqual(va.load(missing, required=False), [])
        with self.assertRaises(FileNotFoundError):
            va.load(missing)


class ValidationTests(unittest.TestCase):
    def _bad(self, mutate):
        d = doc()
        mutate(d["agreements"])
        with self.assertRaises(ValueError) as cm:
            va.parse(d)
        return str(cm.exception)

    def test_rate_out_of_range_is_rejected(self):
        self.assertIn("rate_pct", self._bad(lambda a: a[0].update(rate_pct=0)))
        self.assertIn("rate_pct", self._bad(lambda a: a[0].update(rate_pct=150)))

    def test_basis_must_fit_the_kind(self):
        self.assertIn("basis", self._bad(lambda a: a[0].update(basis="net_ppm")))

    def test_margin_guarantee_needs_asins_and_a_guarantee(self):
        self.assertIn("asins", self._bad(lambda a: a[3].update(asins=[])))
        self.assertIn("guaranteed_net_ppm_pct",
                      self._bad(lambda a: a[3].pop("guaranteed_net_ppm_pct")))

    def test_rate_only_on_accruals(self):
        self.assertIn("only applies", self._bad(lambda a: a[3].update(rate_pct=5)))

    def test_dates_and_renewal_flag(self):
        self.assertIn("before start", self._bad(lambda a: a[0].update(end="2026-01-01")))
        self.assertIn("YYYY-MM-DD", self._bad(lambda a: a[0].update(start="4/1/26")))
        self.assertIn("auto_renew", self._bad(lambda a: a[0].update(auto_renew="yes")))

    def test_duplicate_ids(self):
        self.assertIn("duplicate", self._bad(lambda a: a[1].update(id="A1")))

    def test_unknown_keys_are_kept_not_rejected(self):
        d = doc()
        d["agreements"][0]["buyer"] = "someone"
        self.assertEqual(va.parse(d)[0].extra, {"buyer": "someone"})


class CoverageTests(unittest.TestCase):
    def setUp(self):
        self.ag = va.parse(copy.deepcopy(doc()))

    def test_term_and_assumed_renewal(self):
        coop = self.ag[0]
        self.assertFalse(coop.covers(date(2026, 1, 31)))
        self.assertTrue(coop.covers(date(2026, 11, 15)))
        self.assertFalse(coop.renewed_on(date(2026, 11, 15)))
        self.assertTrue(coop.covers(date(2027, 6, 1)))
        self.assertTrue(coop.renewed_on(date(2027, 6, 1)))

    def test_no_renewal_means_it_ends(self):
        cost_support = self.ag[3]
        self.assertTrue(cost_support.covers(date(2026, 7, 31)))
        self.assertFalse(cost_support.covers(date(2026, 8, 1)))

    def test_accrual_pct_by_basis_and_vendor_code(self):
        d = date(2026, 11, 15)
        self.assertEqual(va.accrual_pct(self.ag, d, "net_receipts_cost"), 9.0)
        self.assertEqual(va.accrual_pct(self.ag, d, "total_receipts_cost"), 3.0)
        self.assertEqual(va.accrual_pct(self.ag, d, "net_receipts_cost", "V3"), 2.0)
        # before the damage term starts only co-op applies
        self.assertEqual(va.accrual_pct(self.ag, date(2026, 2, 15), "net_receipts_cost"), 7.0)

    def test_active_on_filters_by_code(self):
        self.assertEqual([a.id for a in va.active_on(self.ag, date(2026, 6, 1), "V1")],
                         ["A1", "A2", "C1"])


if __name__ == "__main__":
    unittest.main()
