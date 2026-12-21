"""Hermetic tests for amazon_vendor_sync.py and warehouse/amazon_vendor.py.

No network (every Amazon call is mocked), no database file (in-memory SQLite).
Pins: the vendor token is the ONLY refresh token read; FATAL reasons are
classified (not yet available / out of range / other); the 14-day chunking;
row shaping (money + currency, NULL for measures a view does not report);
per-day coverage and the step-back on an unpublished day; delete-then-insert
on a re-pulled day; --resume skipping settled days; status and exit codes.
"""
from __future__ import annotations

import gzip
import json
import sqlite3
import unittest
from datetime import date
from unittest import mock

import requests

import amazon_vendor_sync as vs
from warehouse import amazon_vendor as av
from warehouse import net

ENV = {"SPAPI_CLIENT_ID": "cid", "SPAPI_CLIENT_SECRET": "csecret",
       "SPAPI_VENDOR_REFRESH_TOKEN": "vendor-rt", "SPAPI_REFRESH_TOKEN": "seller-rt",
       "SPAPI_MARKETPLACE_ID": "ATVPDKIKX0DER", "SPAPI_REGION": "NA"}


class _Resp:
    def __init__(self, status=200, payload=None, content=b"", text=""):
        self.status_code = status
        self._payload = payload
        self.content = content
        self.text = text or json.dumps(payload or {})
        self.headers = {}

    def json(self):
        return self._payload


def _money(x):
    return {"amount": x, "currencyCode": "USD"}


def sales_doc(days, asins=("B01", "B02"), view="MANUFACTURING", per_unit=10.0):
    """A GET_VENDOR_SALES_REPORT document: dense rows, aggregate = sum."""
    by_asin, agg = [], []
    for d in days:
        tot = {"ou": 0, "su": 0}
        for i, a in enumerate(asins, start=1):
            rec = {"startDate": d, "endDate": d, "asin": a, "customerReturns": 0,
                   "shippedCogs": _money(per_unit * i / 2), "shippedRevenue": _money(per_unit * i),
                   "shippedUnits": i}
            if view == "MANUFACTURING":
                rec.update(orderedRevenue=_money(per_unit * i), orderedUnits=i)
            by_asin.append(rec)
            tot["su"] += i
        agg.append({"startDate": d, "endDate": d, "shippedUnits": tot["su"],
                    "shippedRevenue": _money(per_unit * tot["su"]),
                    "shippedCogs": _money(per_unit * tot["su"] / 2), "customerReturns": 0,
                    **({"orderedUnits": tot["su"], "orderedRevenue": _money(per_unit * tot["su"])}
                       if view == "MANUFACTURING" else {})})
    return {"reportSpecification": {"reportType": "GET_VENDOR_SALES_REPORT",
                                    "lastUpdatedDate": "2026-11-27"},
            "salesAggregate": agg, "salesByAsin": by_asin}


def mem() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    vs.ensure_schema(conn)
    return conn


class AuthTests(unittest.TestCase):
    def setUp(self):
        av._token.update(value="", expires_at=0.0)

    def test_token_exchange_uses_the_vendor_refresh_token_only(self):
        with mock.patch.dict("os.environ", ENV), \
                mock.patch.object(av.net, "request",
                                  return_value=_Resp(payload={"access_token": "AT",
                                                              "expires_in": 3600})) as req:
            self.assertEqual(av.access_token(), "AT")
        sent = req.call_args.kwargs["data"]
        self.assertEqual(sent["refresh_token"], "vendor-rt")
        self.assertNotIn("seller-rt", json.dumps(sent))

    def test_token_failure_does_not_echo_the_body(self):
        with mock.patch.dict("os.environ", ENV), \
                mock.patch.object(av.net, "request",
                                  return_value=_Resp(400, {"error": "x"}, text="secret-ish")):
            with self.assertRaises(RuntimeError) as cm:
                av.access_token()
        self.assertNotIn("secret-ish", str(cm.exception))

    def test_token_exchange_rides_out_a_connection_reset(self):
        reset = requests.ConnectionError(("aborted", ConnectionResetError(10054, "closed")))
        ok = _Resp(payload={"access_token": "AT2", "expires_in": 3600})
        with mock.patch.dict("os.environ", ENV), \
                mock.patch.object(net.requests, "request", side_effect=[reset, ok]) as req, \
                mock.patch.object(net, "backoff", return_value=0):
            self.assertEqual(av.access_token(), "AT2")
        self.assertEqual(req.call_count, 2)

    def test_missing_env_names_the_vendor_token(self):
        env = {k: v for k, v in ENV.items() if k != "SPAPI_VENDOR_REFRESH_TOKEN"}
        with mock.patch.dict("os.environ", env, clear=True):
            self.assertEqual(av.missing_env(), ["SPAPI_VENDOR_REFRESH_TOKEN"])


class ReportPlumbingTests(unittest.TestCase):
    def _fatal(self, reason):
        with mock.patch.object(av, "download_document", return_value={"errorDetails": reason}):
            return av._fatal("GET_VENDOR_SALES_REPORT",
                             {"processingStatus": "FATAL", "reportDocumentId": "d"})

    def test_fatal_reasons_are_classified(self):
        self.assertIsInstance(self._fatal(
            "The report data for the requested date range is not yet available."),
            av.ReportNotYetAvailable)
        self.assertIsInstance(self._fatal(
            "describe a prohibited date range ... maximum lookback window"),
            av.ReportOutOfRange)
        e = self._fatal("reportPeriod=DAY can only have a maximum length of 15 days")
        self.assertIs(type(e), av.ReportFatal)

    def test_check_report_raises_typed_errors_and_treats_poll_failure_as_pending(self):
        with mock.patch.object(av, "get_json", side_effect=RuntimeError("HTTP 503")):
            self.assertEqual(av.check_report("T", "1"), ("PENDING", None))
        with mock.patch.object(av, "get_json", return_value={"processingStatus": "CANCELLED"}):
            with self.assertRaises(av.ReportCancelled):
                av.check_report("T", "1")
        with mock.patch.object(av, "get_json",
                               return_value={"processingStatus": "DONE",
                                             "reportDocumentId": "doc"}):
            self.assertEqual(av.check_report("T", "1"), ("DONE", "doc"))

    def test_download_gunzips_by_magic_bytes(self):
        body = json.dumps({"salesByAsin": []}).encode()
        for raw in (gzip.compress(body), body):
            with mock.patch.object(av, "get_json", return_value={"url": "https://s3/x"}), \
                    mock.patch.object(av.net, "request", return_value=_Resp(content=raw)):
                self.assertEqual(av.download_document("d"), {"salesByAsin": []})

    def test_an_expired_document_url_is_refetched_once(self):
        body = json.dumps({"salesByAsin": []}).encode()
        with mock.patch.object(av, "get_json",
                               side_effect=[{"url": "https://s3/old"},
                                            {"url": "https://s3/new"}]) as meta, \
                mock.patch.object(av.net, "request",
                                  side_effect=[_Resp(403), _Resp(content=body)]) as req:
            self.assertEqual(av.download_document("d"), {"salesByAsin": []})
        self.assertEqual(meta.call_count, 2)
        self.assertEqual(req.call_args.args[1], "https://s3/new")

    def test_get_json_waits_out_a_persistent_429(self):
        waits = []
        with mock.patch.dict("os.environ", ENV), \
                mock.patch.object(av, "access_token", return_value="AT"), \
                mock.patch.object(av.net, "request",
                                  side_effect=[_Resp(429), _Resp(429),
                                               _Resp(payload={"url": "u"})]):
            self.assertEqual(av.get_json("/reports/2021-06-30/documents/d",
                                         sleep=waits.append), {"url": "u"})
        self.assertEqual(waits, [60, 60])

    def test_create_report_sends_day_range_and_options(self):
        with mock.patch.dict("os.environ", ENV), \
                mock.patch.object(av, "access_token", return_value="AT"), \
                mock.patch.object(av.net, "request",
                                  return_value=_Resp(202, {"reportId": "42"})) as req:
            rid = av.create_report("GET_VENDOR_SALES_REPORT", "2026-11-16", "2026-11-22",
                                   {"reportPeriod": "DAY"})
        self.assertEqual(rid, "42")
        body = req.call_args.kwargs["json"]
        self.assertEqual(body["dataStartTime"], "2026-11-16T00:00:00Z")
        self.assertEqual(body["dataEndTime"], "2026-11-22T23:59:59Z")
        self.assertEqual(body["reportOptions"], {"reportPeriod": "DAY"})


class PureHelperTests(unittest.TestCase):
    def test_chunks_are_contiguous_capped_and_newest_first(self):
        days = vs.days_between(date(2026, 10, 1), date(2026, 10, 31))
        chunks = vs.chunk_days(days)
        self.assertEqual(chunks[0], (date(2026, 10, 29), date(2026, 10, 31)))
        self.assertTrue(all((e - s).days + 1 <= vs.MAX_DAYS_PER_REPORT for s, e in chunks))
        self.assertEqual(sum((e - s).days + 1 for s, e in chunks), 31)

    def test_chunks_never_bridge_a_gap(self):
        days = [date(2026, 11, 1), date(2026, 11, 2), date(2026, 11, 5)]
        self.assertEqual(vs.chunk_days(days), [(date(2026, 11, 5), date(2026, 11, 5)),
                                               (date(2026, 11, 1), date(2026, 11, 2))])

    def test_default_window_ends_lag_days_back(self):
        self.assertEqual(vs.default_window(date(2026, 11, 30), 14),
                         (date(2026, 11, 14), date(2026, 11, 27)))

    def test_options(self):
        sales, traffic = vs.FAMILIES["sales"], vs.FAMILIES["traffic"]
        self.assertEqual(vs.options_for(sales, "MANUFACTURING", "RETAIL"),
                         {"reportPeriod": "DAY", "distributorView": "MANUFACTURING",
                          "sellingProgram": "RETAIL"})
        self.assertEqual(vs.options_for(traffic, "MANUFACTURING", "RETAIL"),
                         {"reportPeriod": "DAY"})
        self.assertEqual(vs.options_key(traffic, "SOURCING", "RETAIL"), "")

    def test_shape_rows_money_currency_and_null_for_unreported_measures(self):
        doc = sales_doc(["2026-11-16"], view="SOURCING")
        rows, agg, last = vs.shape_rows(vs.FAMILIES["sales"], doc, "SOURCING", "RETAIL",
                                        "r1", "now")
        self.assertEqual(last, "2026-11-27")
        r = rows[0]
        self.assertIsNone(r["ordered_revenue"])          # SOURCING has no ordered*
        self.assertIsNone(r["ordered_units"])
        self.assertEqual((r["shipped_revenue"], r["currency"]), (10.0, "USD"))
        self.assertEqual((r["distributor_view"], r["selling_program"]), ("SOURCING", "RETAIL"))
        self.assertNotIn("asin", agg[0])

    def test_mixed_currency_in_one_row_raises(self):
        doc = sales_doc(["2026-11-16"], asins=("B01",))
        doc["salesByAsin"][0]["shippedCogs"]["currencyCode"] = "CAD"
        with self.assertRaises(ValueError):
            vs.shape_rows(vs.FAMILIES["sales"], doc, "MANUFACTURING", "RETAIL", "r", "now")

    def test_day_verdicts(self):
        fam = vs.FAMILIES["sales"]
        days = [date(2026, 11, 16), date(2026, 11, 17)]
        doc = sales_doc(["2026-11-16"])
        rows, agg, _ = vs.shape_rows(fam, doc, "MANUFACTURING", "RETAIL", "r", "now")
        v = vs.day_verdicts(fam, days, rows, agg)
        self.assertEqual(v["2026-11-16"]["status"], "complete")
        self.assertEqual(v["2026-11-17"]["status"], "missing")
        agg[0]["shipped_units"] += 50                    # sections disagree
        self.assertEqual(vs.day_verdicts(fam, days[:1], rows, agg)["2026-11-16"]["status"],
                         "mismatch")


class StoreTests(unittest.TestCase):
    def test_schema_is_idempotent_and_migrates_a_missing_column(self):
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE amazon_vendor_traffic_daily (date TEXT NOT NULL, "
                     "asin TEXT NOT NULL, last_updated_date TEXT, report_id TEXT, "
                     "synced_at TEXT NOT NULL, PRIMARY KEY (date, asin))")
        vs.ensure_schema(conn)
        vs.ensure_schema(conn)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(amazon_vendor_traffic_daily)")}
        self.assertIn("glance_views", cols)
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for fam in vs.FAMILIES.values():
            self.assertIn(fam.table, tables)
            self.assertIn(fam.table + "_total", tables)
        self.assertIn("amazon_vendor_coverage", tables)

    def test_store_report_writes_rows_totals_and_coverage(self):
        conn = mem()
        fam = vs.FAMILIES["sales"]
        doc = sales_doc(["2026-11-16", "2026-11-17"])
        v = vs.store_report(conn, fam, "MANUFACTURING", "RETAIL", date(2026, 11, 16),
                            date(2026, 11, 18), doc, "rid", "now")
        self.assertEqual({k: x["status"] for k, x in v.items()},
                         {"2026-11-16": "complete", "2026-11-17": "complete",
                          "2026-11-18": "missing"})
        self.assertEqual(conn.execute(
            "SELECT COUNT(*), SUM(shipped_units) FROM amazon_vendor_sales_daily").fetchone(),
            (4, 6))
        self.assertEqual(conn.execute(
            "SELECT SUM(shipped_units) FROM amazon_vendor_sales_daily_total").fetchone()[0], 6)
        cov = dict(conn.execute("SELECT date, status FROM amazon_vendor_coverage "
                                "WHERE options_key='MANUFACTURING/RETAIL'").fetchall())
        self.assertEqual(cov["2026-11-18"], "missing")

    def test_a_repulled_day_drops_an_asin_that_disappeared(self):
        conn = mem()
        fam = vs.FAMILIES["sales"]
        d = date(2026, 11, 16)
        vs.store_report(conn, fam, "MANUFACTURING", "RETAIL", d, d,
                        sales_doc(["2026-11-16"], asins=("B01", "B02")), "r1", "t1")
        vs.store_report(conn, fam, "MANUFACTURING", "RETAIL", d, d,
                        sales_doc(["2026-11-16"], asins=("B01",)), "r2", "t2")
        self.assertEqual([r[0] for r in conn.execute(
            "SELECT asin FROM amazon_vendor_sales_daily")], ["B01"])
        self.assertEqual(conn.execute(
            "SELECT attempts FROM amazon_vendor_coverage WHERE date='2026-11-16'").fetchone()[0], 2)

    def test_views_are_stored_side_by_side_not_overwritten(self):
        conn = mem()
        fam = vs.FAMILIES["sales"]
        d = date(2026, 11, 16)
        vs.store_report(conn, fam, "MANUFACTURING", "RETAIL", d, d,
                        sales_doc(["2026-11-16"]), "r1", "t")
        vs.store_report(conn, fam, "SOURCING", "RETAIL", d, d,
                        sales_doc(["2026-11-16"], view="SOURCING"), "r2", "t")
        self.assertEqual(conn.execute(
            "SELECT COUNT(DISTINCT distributor_view) FROM amazon_vendor_sales_daily").fetchone()[0],
            2)

    def test_settled_days_reads_complete_and_out_of_range_only(self):
        conn = mem()
        fam = vs.FAMILIES["traffic"]
        for ds, st in (("2026-11-01", "complete"), ("2026-11-02", "not_published"),
                       ("2026-11-03", "out_of_range")):
            vs.record_coverage(conn, "traffic", "", ds, st, "now")
        got = vs.settled_days(conn, fam, "", vs.days_between(date(2026, 11, 1),
                                                             date(2026, 11, 3)))
        self.assertEqual(got, {"2026-11-01", "2026-11-03"})


class PoolTests(unittest.TestCase):
    def _tallies(self, *keys):
        return {k: vs.Tally(days={}, errors=[]) for k in keys}

    def test_unpublished_end_steps_back_and_is_recorded(self):
        conn = mem()
        fam = vs.FAMILIES["sales"]
        created = []

        def create(rt, s, e, opts):
            created.append((s, e))
            return f"r{len(created)}"

        def check(rt, rid):
            if rid == "r1":
                raise av.ReportNotYetAvailable("not yet available")
            return "DONE", "doc"

        tallies = self._tallies("sales")
        with mock.patch.object(av, "create_report", side_effect=create), \
                mock.patch.object(av, "check_report", side_effect=check), \
                mock.patch.object(av, "download_document",
                                  return_value=sales_doc(["2026-11-16", "2026-11-17"])):
            vs.run_pool(conn, [vs.Request(fam, date(2026, 11, 16), date(2026, 11, 18))],
                        "MANUFACTURING", "RETAIL", "now", tallies, sleep=lambda s: None)
        self.assertEqual(created, [("2026-11-16", "2026-11-18"), ("2026-11-16", "2026-11-17")])
        self.assertEqual(tallies["sales"].days, {"2026-11-18": "not_published",
                                                 "2026-11-16": "complete",
                                                 "2026-11-17": "complete"})
        status, msg = vs.family_status(tallies["sales"], 3)
        self.assertEqual(status, "degraded")
        self.assertIn("not_published: 2026-11-18", msg)

    def test_out_of_range_days_are_settled_and_do_not_degrade(self):
        conn = mem()
        fam = vs.FAMILIES["traffic"]
        tallies = self._tallies("traffic")
        with mock.patch.object(av, "create_report", return_value="r1"), \
                mock.patch.object(av, "check_report",
                                  side_effect=av.ReportOutOfRange("prohibited date range")):
            vs.run_pool(conn, [vs.Request(fam, date(2022, 1, 1), date(2022, 1, 2))],
                        "MANUFACTURING", "RETAIL", "now", tallies, sleep=lambda s: None)
        self.assertEqual(set(tallies["traffic"].days.values()), {"out_of_range"})
        self.assertEqual(vs.family_status(tallies["traffic"], 2)[0], "ok")
        self.assertEqual(len(vs.settled_days(conn, fam, "", [date(2022, 1, 1),
                                                             date(2022, 1, 2)])), 2)

    def test_a_create_error_is_an_error_and_the_rest_still_run(self):
        conn = mem()
        sales, traffic = vs.FAMILIES["sales"], vs.FAMILIES["traffic"]
        tallies = self._tallies("sales", "traffic")
        doc = {"reportSpecification": {}, "trafficAggregate": [
            {"startDate": "2026-11-16", "glanceViews": 5}],
            "trafficByAsin": [{"startDate": "2026-11-16", "asin": "B01", "glanceViews": 5}]}

        def create(rt, s, e, opts):
            if rt == sales.report_type:
                raise RuntimeError("HTTP 403")
            return "t1"

        with mock.patch.object(av, "create_report", side_effect=create), \
                mock.patch.object(av, "check_report", return_value=("DONE", "doc")), \
                mock.patch.object(av, "download_document", return_value=doc):
            d = date(2026, 11, 16)
            vs.run_pool(conn, [vs.Request(sales, d, d), vs.Request(traffic, d, d)],
                        "MANUFACTURING", "RETAIL", "now", tallies, sleep=lambda s: None)
        self.assertEqual(vs.family_status(tallies["sales"], 1)[0], "error")
        self.assertEqual(vs.family_status(tallies["traffic"], 1)[0], "ok")

    def test_a_report_that_never_finishes_times_out_as_an_error(self):
        conn = mem()
        fam = vs.FAMILIES["traffic"]
        tallies = self._tallies("traffic")
        ticks = iter(range(0, 10_000, 1000))
        with mock.patch.object(av, "create_report", return_value="r1"), \
                mock.patch.object(av, "check_report", return_value=("PENDING", None)):
            vs.run_pool(conn, [vs.Request(fam, date(2026, 11, 16), date(2026, 11, 16))],
                        "MANUFACTURING", "RETAIL", "now", tallies, sleep=lambda s: None,
                        timeout_min=1, clock=lambda: next(ticks))
        self.assertIn("timed out", tallies["traffic"].errors[0])


class StatusTests(unittest.TestCase):
    def test_empty_success_is_degraded(self):
        t = vs.Tally(days={"2026-11-16": "complete"}, errors=[], rows=0)
        self.assertEqual(vs.family_status(t, 1)[0], "degraded")

    def test_unanswered_days_degrade(self):
        t = vs.Tally(days={"2026-11-16": "complete"}, errors=[], rows=5)
        self.assertEqual(vs.family_status(t, 2)[0], "degraded")

    def test_exit_codes(self):
        self.assertEqual(vs.exit_code(["ok", "ok"], False), 0)
        self.assertEqual(vs.exit_code(["ok", "degraded"], False), vs.EXIT_PAUSE)
        self.assertEqual(vs.exit_code(["degraded"], True), 0)
        self.assertEqual(vs.exit_code(["degraded", "error"], True), 1)


class _Conn:
    """Shares one in-memory connection across main()'s connect/close calls."""

    def __init__(self, conn):
        self._c = conn

    def __getattr__(self, name):
        return getattr(self._c, name)

    def __enter__(self):
        return self._c.__enter__()

    def __exit__(self, *a):
        return self._c.__exit__(*a)

    def close(self):
        pass


class MainTests(unittest.TestCase):
    def _patches(self, conn):
        return [mock.patch.dict("os.environ", ENV),
                mock.patch.object(vs.warehouse_db, "init_db"),
                mock.patch.object(vs.warehouse_db, "connect", return_value=_Conn(conn)),
                mock.patch.object(vs.warehouse_db, "log_sync")]

    def test_dry_run_requests_nothing_and_writes_nothing(self):
        conn = sqlite3.connect(":memory:")
        ps = self._patches(conn)
        for p in ps:
            p.start()
        self.addCleanup(mock.patch.stopall)
        with mock.patch.object(vs.warehouse_db.DB_PATH.__class__, "exists", return_value=False), \
                mock.patch.object(av, "access_token", return_value="AT"), \
                mock.patch.object(av, "create_report") as create:
            code = vs.main(["--dry-run", "--start", "2026-11-01", "--end", "2026-11-20"])
        self.assertEqual(code, 0)
        create.assert_not_called()
        vs.warehouse_db.log_sync.assert_not_called()

    def test_resume_skips_settled_days_and_logs_per_family(self):
        conn = mem()
        for d in vs.days_between(date(2026, 11, 1), date(2026, 11, 10)):
            vs.record_coverage(conn, "traffic", "", d.isoformat(), "complete", "t")
        for p in self._patches(conn):
            p.start()
        self.addCleanup(mock.patch.stopall)
        doc = {"reportSpecification": {},
               "trafficAggregate": [{"startDate": f"2026-11-{n}", "glanceViews": 1}
                                    for n in (11, 12)],
               "trafficByAsin": [{"startDate": f"2026-11-{n}", "asin": "B01", "glanceViews": 1}
                                 for n in (11, 12)]}
        with mock.patch.object(av, "create_report", return_value="r1") as create, \
                mock.patch.object(av, "check_report", return_value=("DONE", "doc")), \
                mock.patch.object(av, "download_document", return_value=doc), \
                mock.patch.object(vs.time, "sleep"):
            code = vs.main(["--only", "traffic", "--start", "2026-11-01", "--end", "2026-11-12",
                            "--resume"])
        self.assertEqual(code, 0)
        self.assertEqual(create.call_args.args[1:3], ("2026-11-11", "2026-11-12"))
        platform, _, rows, status, msg = vs.warehouse_db.log_sync.call_args.args
        self.assertEqual((platform, rows, status), ("amazon_vendor_traffic", 2, "ok"))
        self.assertIn("2026-11-01..2026-11-12", msg)

    def test_missing_vendor_token_exits_nonzero_without_calls(self):
        env = {k: v for k, v in ENV.items() if k != "SPAPI_VENDOR_REFRESH_TOKEN"}
        with mock.patch.dict("os.environ", env, clear=True), \
                mock.patch.object(av, "create_report") as create:
            self.assertEqual(vs.main(["--only", "sales"]), 1)
        create.assert_not_called()

    def test_unknown_only_value_is_rejected(self):
        with self.assertRaises(SystemExit):
            vs.main(["--only", "orders"])


if __name__ == "__main__":
    unittest.main()
