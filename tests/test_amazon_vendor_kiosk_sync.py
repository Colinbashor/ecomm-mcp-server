"""Hermetic tests for amazon_vendor_kiosk_sync.py: no network, in-memory SQLite.

Pins: the query selects only manufacturingView, never vendorCode, never
forecasting, at WEEK grain; metric shaping (rates as fractions, money,
units) and the per-unit x units estimates; "UNKNOWN"/blank catalog values
treated as NULL and never overwriting a stored value; Sun-Sat week
arithmetic and the publication lag; <=13-week query chunks that never
bridge a gap; a week missing from the document recorded `missing` and the
run paused (75); --resume skipping complete weeks; a re-pulled week
replacing its rows; DONE without a document = no data; FATAL raising with
the error document's reason; dry run submitting nothing.
"""
from __future__ import annotations

import json
import sqlite3
import unittest
from datetime import date
from unittest import mock

import amazon_vendor_kiosk_sync as dk
from warehouse import amazon_vendor as av

ENV = {"SPAPI_CLIENT_ID": "cid", "SPAPI_CLIENT_SECRET": "cs",
       "SPAPI_VENDOR_REFRESH_TOKEN": "vendor-rt", "SPAPI_MARKETPLACE_ID": "ATVPDKIKX0DER"}


def _m(x):
    return {"amount": x, "currencyCode": "USD"}


def metrics(units=100, per_unit=3.0, roos=0.0139):
    return {"costs": {"contraCogsPerUnit": _m(per_unit), "averageSalesDiscount": _m(0.5),
                      "netPPM": 0.49, "shippedCogs": _m(2000.0)},
            "shippedOrders": {"shippedUnitsWithRevenue": {"units": units, "value": _m(3500.0)}},
            "productAvailability": {"sourceableROOS": roos, "ultraFastTrack": 0.0,
                                    "sellableOnHandInventory": {"units": 50, "value": _m(900.0)}},
            "sourcing": {"vendorConfirmationRate": 0.98, "overallVendorLeadTime": 18.9},
            "traffic": {"glanceViews": 1234, "lostFeaturedOffer": 0.0056}}


def view(start="2026-11-15", end="2026-11-21", asins=("B01", "B02"), title="Trail Shoe"):
    return {"startDate": start, "endDate": end, "marketplaceId": "ATVPDKIKX0DER",
            "totals": metrics(units=1000, per_unit=3.3),
            "metrics": [{"groupByKey": {"asin": a, "parentAsin": "P1", "upc": "UNKNOWN",
                                        "ean": "", "modelNumber": "SKU-001",
                                        "productTitle": title, "brand": "Acme"},
                         "metrics": metrics()} for a in asins]}


def mem():
    conn = sqlite3.connect(":memory:")
    dk.ensure_schema(conn)
    return conn


class QueryTests(unittest.TestCase):
    def test_query_shape(self):
        q = dk.build_query(date(2026, 11, 15), date(2026, 11, 21))
        self.assertIn('manufacturingView(startDate: "2026-11-15", endDate: "2026-11-21", '
                      'aggregateBy: WEEK)', q)
        self.assertNotIn("sourcingView", q)          # one view per query
        self.assertNotIn("vendorCode", q)            # disables the cost metrics
        self.assertNotIn("forecasting", q)           # DAY grain only
        self.assertIn("contraCogsPerUnit", q)
        self.assertEqual(q.count("{"), q.count("}"))


class ShapeTests(unittest.TestCase):
    def test_metric_row_and_estimates(self):
        r = dk.metric_row(metrics(units=100, per_unit=3.0))
        self.assertEqual((r["shipped_units"], r["contra_cogs_per_unit"], r["est_contra_cogs"],
                          r["est_sales_discount"], r["sourceable_roos_frac"],
                          r["sellable_on_hand_units"], r["currency"]),
                         (100, 3.0, 300.0, 50.0, 0.0139, 50, "USD"))

    def test_missing_metrics_are_null_not_zero(self):
        r = dk.metric_row({"costs": {"contraCogsPerUnit": None}})
        self.assertIsNone(r["est_contra_cogs"])
        self.assertIsNone(r["glance_views"])

    def test_week_rows_cleans_catalog(self):
        total, rows, cat = dk.week_rows(view(), "Q1", "now")
        self.assertEqual((total["week_start"], total["est_contra_cogs"]), ("2026-11-15", 3300.0))
        self.assertEqual([r["asin"] for r in rows], ["B01", "B02"])
        self.assertEqual((cat[0]["upc"], cat[0]["ean"], cat[0]["model_number"]),
                         (None, None, "SKU-001"))


class WeekTests(unittest.TestCase):
    def test_last_complete_saturday_respects_lag(self):
        # Tuesday 2026-12-01: Saturday 11-28 is only 3 days old -> allowed
        self.assertEqual(dk.last_complete_saturday(date(2026, 12, 1)), date(2026, 11, 28))
        # Monday 2026-11-30: 11-28 is 2 days old -> previous Saturday
        self.assertEqual(dk.last_complete_saturday(date(2026, 11, 30)), date(2026, 11, 21))

    def test_weeks_and_chunks(self):
        sundays = dk.weeks_between(date(2026, 8, 5), date(2026, 11, 28))
        self.assertEqual(sundays[0], date(2026, 8, 2))   # the week containing the start
        self.assertTrue(all(s.weekday() == 6 for s in sundays))
        self.assertEqual(sundays[-1], date(2026, 11, 22))
        ch = dk.chunks(sundays)
        self.assertTrue(all(len(c) <= dk.WEEKS_PER_QUERY for c in ch))
        self.assertEqual(sum(len(c) for c in ch), len(sundays))
        gap = [date(2026, 11, 1), date(2026, 11, 8), date(2026, 11, 22)]
        self.assertEqual(dk.chunks(gap), [gap[:2], gap[2:]])

    def test_inventory_window(self):
        # Tuesday 2026-12-01: current week starts 11-29; 8 weeks incl. it -> from 10-11
        floor = dk.inventory_floor(date(2026, 12, 1))
        self.assertEqual(floor, date(2026, 10, 11))
        sundays = dk.weeks_between(date(2026, 9, 6), date(2026, 11, 28))
        ch = dk.chunks(sundays, floor)
        self.assertTrue(all((c[0] >= floor) == (c[-1] >= floor) for c in ch))  # never straddles
        self.assertIn(floor, [c[0] for c in ch])
        old = dk.build_query(date(2026, 9, 6), date(2026, 9, 12), inventory=False)
        self.assertNotIn("productAvailability", old)   # the whole group, ROOS included
        self.assertIn("vendorConfirmationRate", old)    # sourcing still works for old weeks
        self.assertEqual(old.count("{"), old.count("}"))
        self.assertIn("unhealthyInventory", dk.build_query(date(2026, 11, 1), date(2026, 11, 7)))

    def test_run_drops_inventory_for_old_weeks(self):
        conn = mem()
        seen = []

        def runner(q):
            seen.append("sellableOnHandInventory" in q)
            return "Q", []
        dk.run(conn, [date(2026, 9, 6), date(2026, 11, 22)], "s", runner=runner,
               today=date(2026, 12, 1))
        self.assertEqual(seen, [False, True])


class RunTests(unittest.TestCase):
    def test_stores_week_total_catalog_and_coverage(self):
        conn = mem()
        res = dk.run(conn, [date(2026, 11, 15)], "s1", runner=lambda q: ("Q1", [view()]))
        self.assertEqual(res["weeks_ok"], ["2026-11-15"])
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM amazon_vendor_kiosk_weekly").fetchone()[0], 2)
        self.assertEqual(conn.execute("SELECT est_contra_cogs FROM amazon_vendor_kiosk_weekly_total")
                         .fetchone()[0], 3300.0)
        self.assertEqual(conn.execute("SELECT status, asin_rows FROM amazon_vendor_kiosk_coverage")
                         .fetchone(), ("complete", 2))

    def test_catalog_keeps_stored_value_over_blank(self):
        conn = mem()
        dk.run(conn, [date(2026, 11, 15)], "s1", runner=lambda q: ("Q1", [view(title="Trail Shoe")]))
        dk.run(conn, [date(2026, 11, 22)], "s2",
               runner=lambda q: ("Q2", [view("2026-11-22", "2026-11-28", title="")]))
        self.assertEqual(conn.execute(
            "SELECT product_title, first_seen_week, last_seen_week FROM amazon_vendor_catalog "
            "WHERE asin='B01'").fetchone(), ("Trail Shoe", "2026-11-15", "2026-11-22"))

    def test_repull_replaces_week_rows(self):
        conn = mem()
        dk.run(conn, [date(2026, 11, 15)], "s1", runner=lambda q: ("Q1", [view()]))
        dk.run(conn, [date(2026, 11, 15)], "s2", runner=lambda q: ("Q2", [view(asins=("B01",))]))
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM amazon_vendor_kiosk_weekly").fetchone()[0], 1)

    def test_missing_week_recorded(self):
        conn = mem()
        res = dk.run(conn, [date(2026, 11, 15), date(2026, 11, 22)], "s",
                     runner=lambda q: ("Q1", [view()]))
        self.assertEqual(res["weeks_missing"], ["2026-11-22"])
        self.assertEqual(conn.execute("SELECT status FROM amazon_vendor_kiosk_coverage "
                                      "WHERE week_start='2026-11-22'").fetchone()[0], "missing")
        self.assertEqual(dk.covered_weeks(conn), {"2026-11-15"})


class ApiTests(unittest.TestCase):
    def setUp(self):
        p = mock.patch.dict("os.environ", ENV)
        p.start()
        self.addCleanup(p.stop)

    def test_create_query_waits_out_throttle(self):
        throttled = mock.Mock(status_code=429, text="QuotaExceeded")
        ok = mock.Mock(status_code=202)
        ok.json.return_value = {"queryId": "Q7"}
        waits = []
        with mock.patch.object(av, "_headers", return_value={}), \
                mock.patch.object(dk.net, "request", side_effect=[throttled, throttled, ok]):
            self.assertEqual(dk.create_query("q", sleep=waits.append), "Q7")
        self.assertEqual(waits, [60, 60])

    def test_done_without_document_is_no_data(self):
        with mock.patch.object(dk, "create_query", return_value="Q1"), \
                mock.patch.object(av, "get_json", return_value={"processingStatus": "DONE"}):
            self.assertEqual(dk.run_query("q", sleep=lambda s: None), ("Q1", []))

    def test_done_downloads_jsonl(self):
        doc = (json.dumps(view()) + "\n").encode()
        with mock.patch.object(dk, "create_query", return_value="Q1"), \
                mock.patch.object(av, "get_json",
                                  return_value={"processingStatus": "DONE", "dataDocumentId": "D1"}), \
                mock.patch.object(dk, "_document", return_value=doc):
            qid, lines = dk.run_query("q", sleep=lambda s: None)
        self.assertEqual(lines[0]["startDate"], "2026-11-15")

    def test_fatal_carries_reason(self):
        with mock.patch.object(dk, "create_query", return_value="Q1"), \
                mock.patch.object(av, "get_json",
                                  return_value={"processingStatus": "FATAL", "errorDocumentId": "E1"}), \
                mock.patch.object(dk, "_document", return_value=b'[{"message":"vendorCode disables"}]'):
            with self.assertRaisesRegex(dk.QueryFatal, "vendorCode disables"):
                dk.run_query("q", sleep=lambda s: None)


class MainTests(unittest.TestCase):
    def test_dry_run_submits_nothing(self):
        with mock.patch.dict("os.environ", ENV), \
                mock.patch.object(av, "access_token", return_value="t"), \
                mock.patch.object(dk, "create_query") as cq, \
                mock.patch.object(dk.warehouse_db, "connect") as connect:
            self.assertEqual(dk.main(["--dry-run"]), 0)
        cq.assert_not_called()
        connect.assert_not_called()

    def test_migration_adds_missing_column(self):
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE amazon_vendor_kiosk_weekly (week_start TEXT, week_end TEXT, "
                     "asin TEXT, synced_at TEXT)")
        dk.ensure_schema(conn)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(amazon_vendor_kiosk_weekly)")}
        self.assertTrue({"customer_returns", "est_contra_cogs", "query_id"} <= cols)


if __name__ == "__main__":
    unittest.main()
