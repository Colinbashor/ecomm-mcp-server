"""Hermetic tests for amazon_vendor_forecast_sync.py: no network, in-memory SQLite.

Pins: the report is requested with sellingProgram and NO date range; row
shaping; generations kept side by side (snapshot history is never
overwritten by a newer forecast); a re-pulled generation upserts without
duplicating; rows missing a key are refused; a stale (shifted) generation
flagged `degraded` with exit 0; `degraded` on an empty
document; `error` on a failed report; dry run requesting nothing.
"""
from __future__ import annotations

import sqlite3
import unittest
from unittest import mock

import amazon_vendor_forecast_sync as fc
from warehouse import amazon_vendor as av

ENV = {"SPAPI_CLIENT_ID": "cid", "SPAPI_CLIENT_SECRET": "cs",
       "SPAPI_VENDOR_REFRESH_TOKEN": "vendor-rt", "SPAPI_MARKETPLACE_ID": "ATVPDKIKX0DER"}


def doc(gen="2026-11-29", asins=("B01", "B02"), weeks=2, first_day=6, means=None):
    """`first_day`: December day of the first week's Sunday. `means`: one mean per
    week (default 10.5 each); the other quantiles scale with it."""
    rows = []
    for a in asins:
        for w in range(weeks):
            m = means[w] if means else 10.5
            rows.append({"forecastGenerationDate": gen, "asin": a,
                         "startDate": f"2026-12-{first_day + 7 * w:02d}",
                         "endDate": f"2026-12-{first_day + 6 + 7 * w:02d}",
                         "meanForecastUnits": m, "p70ForecastUnits": m + 1.5,
                         "p80ForecastUnits": m + 2.75, "p90ForecastUnits": m + 4.5})
    return {"reportSpecification": {"reportType": fc.REPORT, "lastUpdatedDate": "2026-11-28",
                                    "reportOptions": {"sellingProgram": "RETAIL"}},
            "forecastByAsin": rows}


def mem():
    conn = sqlite3.connect(":memory:")
    fc.ensure_schema(conn)
    return conn


class ShapeTests(unittest.TestCase):
    def test_rows(self):
        rows = fc.forecast_rows(doc(), "RETAIL", "R1", "now")
        self.assertEqual(len(rows), 4)
        r = rows[0]
        self.assertEqual((r["forecast_generation_date"], r["asin"], r["week_start"], r["week_end"],
                          r["mean_units"], r["p90_units"], r["last_updated_date"], r["report_id"]),
                         ("2026-11-29", "B01", "2026-12-06", "2026-12-12", 10.5, 15.0,
                          "2026-11-28", "R1"))

    def test_missing_key_refused(self):
        d = doc()
        d["forecastByAsin"][0]["asin"] = None
        with self.assertRaises(ValueError):
            fc.forecast_rows(d, "RETAIL", "R1", "now")


class StoreTests(unittest.TestCase):
    def test_generations_side_by_side_and_upsert(self):
        conn = mem()
        n, new = fc.store(conn, fc.forecast_rows(doc("2026-11-22"), "RETAIL", "R0", "a"))
        self.assertEqual((n, new), (4, ["2026-11-22"]))
        n, new = fc.store(conn, fc.forecast_rows(doc("2026-11-29"), "RETAIL", "R1", "b"))
        self.assertEqual(new, ["2026-11-29"])
        n, new = fc.store(conn, fc.forecast_rows(doc("2026-11-29"), "RETAIL", "R2", "c"))
        self.assertEqual(new, [])
        self.assertEqual(conn.execute(
            "SELECT forecast_generation_date, COUNT(*) FROM amazon_vendor_forecast GROUP BY 1").fetchall(),
            [("2026-11-22", 4), ("2026-11-29", 4)])


class StaleCheckTests(unittest.TestCase):
    """A generation that is the previous one moved forward (seen 2026-12-08)."""

    def setUp(self):
        self.conn = mem()
        fc.store(self.conn, fc.forecast_rows(
            doc("2026-11-29", weeks=3, first_day=6, means=[10.0, 20.0, 30.0]), "RETAIL", "R0", "a"))

    def add(self, **kw):
        fc.store(self.conn, fc.forecast_rows(doc("2026-12-06", **kw), "RETAIL", "R1", "b"))
        return fc.stale_check(self.conn, "RETAIL", "2026-12-06")

    def test_shifted_copy_is_stale(self):
        # Same numbers, each week labelled 7 days later.
        self.assertEqual(self.add(weeks=3, first_day=13, means=[10.0, 20.0, 30.0]),
                         {"previous": "2026-11-29", "shift_days": 7, "rows": 6})

    def test_real_refresh_is_not_stale(self):
        self.assertIsNone(self.add(weeks=3, first_day=13, means=[20.0, 31.0, 40.0]))

    def test_unchanged_same_weeks_is_not_stale(self):
        # Demand that happens to be flat is a real forecast, not a shifted one.
        self.assertIsNone(self.add(weeks=3, first_day=13, means=[20.0, 30.0, 30.0]))

    def test_all_zero_overlap_is_not_stale(self):
        conn = mem()
        fc.store(conn, fc.forecast_rows(doc("2026-11-29", means=[0.0, 0.0]), "RETAIL", "R0", "a"))
        fc.store(conn, fc.forecast_rows(doc("2026-12-06", first_day=13, means=[0.0, 0.0]),
                                        "RETAIL", "R1", "b"))
        self.assertIsNone(fc.stale_check(conn, "RETAIL", "2026-12-06"))

    def test_first_generation_is_not_stale(self):
        self.assertIsNone(fc.stale_check(self.conn, "RETAIL", "2026-11-29"))

    def test_other_program_ignored(self):
        fc.store(self.conn, fc.forecast_rows(
            doc("2026-12-06", weeks=3, first_day=13, means=[10.0, 20.0, 30.0]), "FRESH", "R1", "b"))
        self.assertIsNone(fc.stale_check(self.conn, "FRESH", "2026-12-06"))


class MainTests(unittest.TestCase):
    def setUp(self):
        p = mock.patch.dict("os.environ", ENV)
        p.start()
        self.addCleanup(p.stop)
        self.conn = mem()
        self.logged = []
        for target, value in (("init_db", None),):
            q = mock.patch.object(fc.warehouse_db, target, return_value=value)
            q.start()
            self.addCleanup(q.stop)
        conn = self.conn

        class KeepOpen:
            """The script closes its connection; keep ours readable afterwards."""
            def __getattr__(self, name):
                return getattr(conn, name)

            def __enter__(self):
                return conn.__enter__()

            def __exit__(self, *a):
                return conn.__exit__(*a)

            def close(self):
                pass

        q = mock.patch.object(fc.warehouse_db, "connect", return_value=KeepOpen())
        q.start()
        self.addCleanup(q.stop)
        q = mock.patch.object(fc.warehouse_db, "log_sync",
                              side_effect=lambda *a: self.logged.append(a))
        q.start()
        self.addCleanup(q.stop)

    def test_requests_without_date_range(self):
        with mock.patch.object(av, "create_report", return_value="R9") as create, \
                mock.patch.object(av, "wait_report", return_value=doc()):
            self.assertEqual(fc.main([]), 0)
        create.assert_called_once_with(fc.REPORT, None, None, {"sellingProgram": "RETAIL"})
        self.assertEqual(self.logged[-1][3], "ok")
        self.assertEqual(self.conn.execute("SELECT DISTINCT report_id FROM amazon_vendor_forecast")
                         .fetchall(), [("R9",)])

    def test_stale_generation_degrades_but_stores_and_exits_0(self):
        fc.store(self.conn, fc.forecast_rows(doc("2026-11-29", first_day=6), "RETAIL", "R0", "a"))
        with mock.patch.object(av, "create_report", return_value="R9"), \
                mock.patch.object(av, "wait_report", return_value=doc("2026-12-06", first_day=13)):
            self.assertEqual(fc.main([]), 0)
        self.assertEqual(self.logged[-1][3], "degraded")
        self.assertIn("STALE: 2026-12-06 is generation 2026-11-29 moved 7 days later",
                      self.logged[-1][4])
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM amazon_vendor_forecast WHERE forecast_generation_date='2026-12-06'"
        ).fetchone()[0], 4)

    def test_empty_document_degrades(self):
        with mock.patch.object(av, "create_report", return_value="R9"), \
                mock.patch.object(av, "wait_report", return_value={"forecastByAsin": []}):
            self.assertEqual(fc.main([]), 1)
        self.assertEqual(self.logged[-1][3], "degraded")

    def test_fatal_report_is_error(self):
        with mock.patch.object(av, "create_report", return_value="R9"), \
                mock.patch.object(av, "wait_report", side_effect=av.ReportFatal("boom")):
            self.assertEqual(fc.main([]), 1)
        self.assertEqual(self.logged[-1][3], "error")


class CreateReportTests(unittest.TestCase):
    def test_no_dates_omits_range(self):
        resp = mock.Mock(status_code=202)
        resp.json.return_value = {"reportId": "R1"}
        with mock.patch.dict("os.environ", ENV), \
                mock.patch.object(av, "_headers", return_value={}), \
                mock.patch.object(av.net, "request", return_value=resp) as req:
            av.create_report(fc.REPORT, None, None, {"sellingProgram": "RETAIL"})
        body = req.call_args.kwargs["json"]
        self.assertNotIn("dataStartTime", body)
        self.assertNotIn("dataEndTime", body)
        self.assertEqual(body["reportOptions"], {"sellingProgram": "RETAIL"})


class DryRunTests(unittest.TestCase):
    def test_dry_run_requests_nothing(self):
        with mock.patch.dict("os.environ", ENV), \
                mock.patch.object(av, "access_token", return_value="t"), \
                mock.patch.object(av, "create_report") as create, \
                mock.patch.object(fc.warehouse_db, "connect") as connect:
            self.assertEqual(fc.main(["--dry-run"]), 0)
        create.assert_not_called()
        connect.assert_not_called()


if __name__ == "__main__":
    unittest.main()
