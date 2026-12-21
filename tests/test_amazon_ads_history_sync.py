"""Hermetic tests for amazon_ads_history_sync.py: no network, in-memory SQLite.

Pins: event row shaping (Pacific date, '' for missing values), dedupe on the
natural key across overlapping queries, page-number paging, splitting a slice
over the 10,000-record cap, the PRODUCT_TARGETING duplicate shortcut, coverage
rows (including errors), --resume, campaign batching (<= 10 ids), and that an
empty pull is never 'ok'.
"""
from __future__ import annotations

import json
import os
import sqlite3
import unittest
from unittest.mock import patch

import amazon_ads_history_sync as hist


def ev(ts, etype="KEYWORD", eid="1", ctype="BID_AMOUNT", prev="0.50", new="0.49", camp="C1"):
    return {"timestamp": ts, "entityType": etype, "entityId": eid, "changeType": ctype,
            "previousValue": prev, "newValue": new, "metadata": {"campaignId": camp, "adGroupId": "G1"}}


class Resp:
    def __init__(self, code, payload):
        self.status_code, self._p, self.text = code, payload, json.dumps(payload)

    def json(self):
        return self._p


class FakeApi:
    """Serves events from a list, honouring fromDate/toDate, eventTypes and page number."""

    def __init__(self, events, fail_types=(), throttle_first=0):
        self.events, self.fail_types, self.calls, self.throttle = events, set(fail_types), [], throttle_first

    def __call__(self, url, headers, body):
        self.calls.append(body)
        if self.throttle:
            self.throttle -= 1
            return Resp(429, {"message": "Too Many Requests"})
        (etype, spec), = body["eventTypes"].items()
        if etype in self.fail_types:
            return Resp(400, {"message": "bad"})
        ids = set(spec.get("eventTypeIds") or [p["campaignId"] for p in spec.get("parents", [])])
        match = [e for e in self.events
                 if body["fromDate"] <= e["timestamp"] < body["toDate"]
                 and e["metadata"]["campaignId"] in ids
                 and (e["entityType"] == etype or {e["entityType"], etype} <= {"KEYWORD", "PRODUCT_TARGETING"})]
        page = body["pageOffset"]
        chunk = match[page * hist.PAGE:(page + 1) * hist.PAGE]
        pages = (len(match) + hist.PAGE - 1) // hist.PAGE
        return Resp(200, {"events": chunk, "totalRecords": len(match), "maxPageNumber": pages,
                          "pageOffset": page})


def client(api):
    return hist.HistoryClient("https://h", {"Authorization": "x"}, post=api, sleep=lambda s: None, pace=0)


class RowTests(unittest.TestCase):
    def test_event_row_uses_pacific_date_and_empty_strings(self) -> None:
        # 2026-12-01 07:30 UTC = 2026-11-30 23:30 Pacific
        ts = 1796110200000
        row = hist.event_row({"timestamp": ts, "entityType": "CAMPAIGN", "entityId": 99,
                              "changeType": "BUDGET_AMOUNT", "previousValue": None, "newValue": "40"},
                             "acct", "stamp")
        self.assertEqual(row[:7], ("acct", ts, "CAMPAIGN", "99", "BUDGET_AMOUNT", "", "40"))
        self.assertEqual(row[8:10], ("2026-11-30", 23))
        self.assertEqual(row[10], "99")      # a campaign event is its own campaign
        self.assertIsNone(row[12])           # no metadata -> NULL json

    def test_event_types_body(self) -> None:
        self.assertEqual(hist.event_types_body("CAMPAIGN", ["1", "2"]), {"CAMPAIGN": {"eventTypeIds": ["1", "2"]}})
        self.assertEqual(hist.event_types_body("KEYWORD", ["1"]), {"KEYWORD": {"parents": [{"campaignId": "1"}]}})

    def test_slices_cover_the_window_exactly(self) -> None:
        s = hist.slices(0, 20 * hist.DAY_MS)
        self.assertEqual(s[0][0], 0)
        self.assertEqual(s[-1][1], 20 * hist.DAY_MS)
        self.assertTrue(all(a[1] == b[0] for a, b in zip(s, s[1:])))

    def test_batch_size_respects_amazons_limit(self) -> None:
        self.assertLessEqual(hist.BATCH, 10)


class FetchTests(unittest.TestCase):
    def test_pages_by_page_number(self) -> None:
        events = [ev(1000 + i, eid=str(i)) for i in range(450)]
        api = FakeApi(events)
        got, total, status = hist.fetch_type(client(api), 0, 10**6, "KEYWORD", ["C1"])
        self.assertEqual((len(got), total, status), (450, 450, "complete"))
        self.assertEqual([c["pageOffset"] for c in api.calls], [0, 1, 2])

    def test_slice_over_cap_is_split(self) -> None:
        events = [ev(i, eid=str(i)) for i in range(hist.RECORD_CAP + 50)]
        with patch.object(hist, "PAGE", 5000):
            got, total, _ = hist.fetch_type(client(FakeApi(events)), 0, 10**6, "KEYWORD", ["C1"])
        self.assertEqual(len(got), hist.RECORD_CAP + 50)
        self.assertEqual(total, hist.RECORD_CAP + 50)

    def test_product_targeting_equal_total_is_a_duplicate(self) -> None:
        events = [ev(1000 + i, eid=str(i), etype="PRODUCT_TARGETING") for i in range(300)]
        api = FakeApi(events)
        got, total, status = hist.fetch_type(client(api), 0, 10**6, "PRODUCT_TARGETING", ["C1"], keyword_total=300)
        self.assertEqual(status, "duplicate_of_keyword")
        self.assertEqual(len(api.calls), 1)

    def test_throttle_is_backed_off_then_served(self) -> None:
        api = FakeApi([ev(1000)], throttle_first=2)
        got, _, _ = hist.fetch_type(client(api), 0, 10**6, "KEYWORD", ["C1"])
        self.assertEqual(len(got), 1)


class RunTests(unittest.TestCase):
    def setUp(self) -> None:
        self.conn = sqlite3.connect(":memory:")
        hist.ensure_schema(self.conn)

    def test_dedupes_keyword_and_product_targeting_and_reruns(self) -> None:
        events = [ev(1000, eid="1"), ev(2000, eid="2", etype="PRODUCT_TARGETING"), ev(3000, etype="CAMPAIGN", eid="C1")]
        api = FakeApi(events)
        seen, new, fails = hist.run(self.conn, client(api), "acct", 0, hist.DAY_MS, ["C1"], stamp="s")
        self.assertEqual(fails, [])
        self.assertEqual(new, 3)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM amazon_ads_history_events").fetchone()[0], 3)
        _, new2, _ = hist.run(self.conn, client(FakeApi(events)), "acct", 0, hist.DAY_MS, ["C1"], stamp="s")
        self.assertEqual(new2, 0)

    def test_coverage_records_every_request_including_errors(self) -> None:
        api = FakeApi([ev(1000)], fail_types={"AD"})
        _, _, fails = hist.run(self.conn, client(api), "acct", 0, hist.DAY_MS, ["C1"], stamp="s")
        self.assertEqual(len(fails), 1)
        rows = dict(self.conn.execute("SELECT event_type, status FROM amazon_ads_history_coverage"))
        self.assertEqual(rows["AD"], "error")
        self.assertEqual(rows["KEYWORD"], "complete")
        self.assertEqual(len(rows), 1 + len(hist.CHILD_TYPES))

    def test_resume_skips_completed_slices_but_retries_errors(self) -> None:
        hist.run(self.conn, client(FakeApi([ev(1000)], fail_types={"AD"})), "acct", 0, hist.DAY_MS, ["C1"], stamp="s")
        api = FakeApi([ev(1000)])
        hist.run(self.conn, client(api), "acct", 0, hist.DAY_MS, ["C1"], resume=True, stamp="s")
        self.assertEqual([list(c["eventTypes"])[0] for c in api.calls], ["AD"])

    def test_campaigns_are_batched(self) -> None:
        api = FakeApi([])
        ids = [f"C{i}" for i in range(23)]
        hist.run(self.conn, client(api), "acct", 0, hist.DAY_MS, ids, stamp="s")
        camp_calls = [c for c in api.calls if "CAMPAIGN" in c["eventTypes"]]
        self.assertEqual(len(camp_calls), 3)
        self.assertTrue(all(len(c["eventTypes"]["CAMPAIGN"]["eventTypeIds"]) <= 10 for c in camp_calls))


class MainTests(unittest.TestCase):
    def _main(self, run_result):
        os.environ.update({k: "x" for k in hist.REQUIRED_ENV})
        logged = []
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE ad_metrics (platform, date, campaign_id, spend)")
        conn.execute("INSERT INTO ad_metrics VALUES ('amazon', date('now'), 'C1', 5)")
        with patch.object(hist, "_access_token", return_value="t"), \
             patch.object(hist.warehouse_db, "init_db"), \
             patch.object(hist.warehouse_db, "log_sync", side_effect=lambda *a: logged.append(a)), \
             patch.object(hist.sqlite3, "connect", return_value=conn), \
             patch.object(hist, "run", return_value=run_result):
            code = hist.main(["--days", "2"])
        return code, logged[-1][3]

    def test_empty_pull_is_degraded_not_ok(self) -> None:
        self.assertEqual(self._main((0, 0, [])), (0, "degraded"))

    def test_events_ok(self) -> None:
        self.assertEqual(self._main((10, 4, [])), (0, "ok"))

    def test_partial_is_degraded(self) -> None:
        self.assertEqual(self._main((10, 4, ["AD x: boom"])), (0, "degraded"))

    def test_nothing_and_failures_is_error(self) -> None:
        self.assertEqual(self._main((0, 0, ["AD x: boom"])), (1, "error"))


if __name__ == "__main__":
    unittest.main()
