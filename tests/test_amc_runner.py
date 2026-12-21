"""Hermetic tests for amc_runner.py: no network, no database file.

Covers: SQL compaction and query-file parsing (including the shipped
amc_queries/), week/month window choice around AMC's data lag, CSV parsing
(gzip, multi-part, reserved names, type coercion), result-table loading and
window replacement, the submit/poll/download loop against a fake client
(resume of a pending execution, skip of a loaded one, partial failure, pause
on timeout), the exit-code/status mapping, and the HTTP client's request
body, header set, 401 refresh and 415 content-type fallback.
"""
from __future__ import annotations

import gzip
import json
import os
import sqlite3
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

import amc_runner as amc


def _query(name="q1", sql="SELECT 1 AS a") -> amc.Query:
    return amc.Query(name, "", sql, "sha-" + name)


class CompactSqlTests(unittest.TestCase):
    def test_joins_lines_and_drops_full_line_comments(self) -> None:
        text = "-- description: x\nSELECT a,\n  b\n-- note\nFROM t;\n"
        self.assertEqual(amc.compact_sql(text), "SELECT a, b FROM t")

    def test_inline_comment_is_refused(self) -> None:
        with self.assertRaises(ValueError):
            amc.compact_sql("SELECT a -- the a\nFROM t")

    def test_empty_query_is_refused(self) -> None:
        with self.assertRaises(ValueError):
            amc.compact_sql("-- only a comment\n")


class QueryFileTests(unittest.TestCase):
    def test_parse_reads_description_and_hashes_compacted_sql(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "my_query.sql"
            p.write_text("-- description: Hello there\nSELECT 1\n", encoding="utf-8")
            q = amc.parse_query_file(p)
        self.assertEqual((q.name, q.table, q.description, q.sql),
                         ("my_query", "amc_my_query", "Hello there", "SELECT 1"))
        self.assertEqual(len(q.sha256), 64)

    def test_lookback_header_is_parsed_and_widens_the_window(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "yearly.sql"
            p.write_text("-- description: x\n-- lookback_days: 365\nSELECT 1", encoding="utf-8")
            q = amc.parse_query_file(p)
        self.assertEqual(q.lookback_days, 365)
        self.assertEqual(q.window("2026-12-07T00:00:00", "2026-12-14T00:00:00"),
                         ("2025-12-14T00:00:00", "2026-12-14T00:00:00"))
        self.assertEqual(_query().window("L", "H"), ("L", "H"))

    def test_bad_lookback_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "q.sql"
            p.write_text("-- lookback_days: a year\nSELECT 1", encoding="utf-8")
            with self.assertRaises(ValueError):
                amc.parse_query_file(p)

    def test_bad_file_name_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "My-Query.sql"
            p.write_text("SELECT 1", encoding="utf-8")
            with self.assertRaises(ValueError):
                amc.parse_query_file(p)

    def test_unknown_query_name_exits(self) -> None:
        with self.assertRaises(SystemExit):
            amc.load_queries(only=["no_such_query"])

    def test_shipped_queries_all_parse_and_are_single_line(self) -> None:
        queries = amc.load_queries()
        self.assertGreaterEqual(len(queries), 3)
        for q in queries:
            self.assertNotIn("\n", q.sql, q.name)
            self.assertTrue(q.description, f"{q.name} has no description line")


class WindowTests(unittest.TestCase):
    def test_last_full_week_respects_data_lag(self) -> None:
        # Wed 2026-12-16: latest usable day is Mon 12-14, so the week is 12-07..12-13.
        self.assertEqual(amc.last_full_week(date(2026, 12, 16)),
                         (date(2026, 12, 7), date(2026, 12, 13)))
        # Mon 2026-12-14: latest usable day is Sat 12-12, so the week before.
        self.assertEqual(amc.last_full_week(date(2026, 12, 14)),
                         (date(2026, 11, 30), date(2026, 12, 6)))
        # Tue 2026-12-15: latest usable day is Sun 12-13, which closes the week.
        self.assertEqual(amc.last_full_week(date(2026, 12, 15)),
                         (date(2026, 12, 7), date(2026, 12, 13)))

    def test_last_full_month_respects_data_lag(self) -> None:
        self.assertEqual(amc.last_full_month(date(2026, 12, 16)),
                         (date(2026, 11, 1), date(2026, 11, 30)))
        # Dec 1: Nov 29 is the latest usable day, so November is not complete.
        self.assertEqual(amc.last_full_month(date(2026, 12, 1)),
                         (date(2026, 10, 1), date(2026, 10, 31)))
        # Dec 2: Nov 30 is usable, so November is complete.
        self.assertEqual(amc.last_full_month(date(2026, 12, 2)),
                         (date(2026, 11, 1), date(2026, 11, 30)))

    def test_explicit_window_needs_both_ends(self) -> None:
        with self.assertRaises(SystemExit):
            amc.resolve_window("week", "2026-11-01", None, date(2026, 12, 16))
        with self.assertRaises(SystemExit):
            amc.resolve_window("week", "2026-11-30", "2026-11-01", date(2026, 12, 16))
        self.assertEqual(amc.resolve_window("week", "2026-11-01", "2026-11-30",
                                            date(2026, 12, 16)),
                         (date(2026, 11, 1), date(2026, 11, 30)))

    def test_window_bounds_make_the_end_exclusive_next_midnight(self) -> None:
        self.assertEqual(amc.window_bounds(date(2026, 11, 1), date(2026, 11, 30)),
                         ("2026-11-01T00:00:00", "2026-12-01T00:00:00"))


class ParseResultsTests(unittest.TestCase):
    def test_header_normalized_and_values_coerced(self) -> None:
        cols, rows = amc.parse_results(["Campaign ID,campaign,Product Sales,flag\n"
                                        "123456789012,Brand - Shoes,12.50,\n"])
        self.assertEqual(cols, ["campaign_id", "campaign", "product_sales", "flag"])
        self.assertEqual(rows, [(123456789012, "Brand - Shoes", 12.5, None)])

    def test_multiple_parts_are_concatenated(self) -> None:
        cols, rows = amc.parse_results(["a,b\n1,2\n", "a,b\n3,4\n"])
        self.assertEqual(rows, [(1, 2), (3, 4)])

    def test_parts_with_different_headers_are_refused(self) -> None:
        with self.assertRaises(ValueError):
            amc.parse_results(["a,b\n1,2\n", "a,c\n3,4\n"])

    def test_reserved_column_is_refused(self) -> None:
        with self.assertRaises(ValueError):
            amc.parse_results(["window_start,b\n1,2\n"])

    def test_empty_result(self) -> None:
        self.assertEqual(amc.parse_results([""]), ([], []))

    def test_decode_result_handles_gzip_and_bom(self) -> None:
        self.assertEqual(amc.decode_result(gzip.compress("a,b\n".encode())), "a,b\n")
        self.assertEqual(amc.decode_result("﻿a,b\n".encode("utf-8")), "a,b\n")


class ExecutionIdTests(unittest.TestCase):
    def test_wrapped_and_flat_shapes(self) -> None:
        self.assertEqual(amc.execution_id_of(
            {"workflowExecution": {"workflowExecutionId": "e1"}}), "e1")
        self.assertEqual(amc.execution_id_of({"workflowExecutionId": "e2"}), "e2")
        self.assertIsNone(amc.execution_id_of({}))


def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    amc.ensure_schema(conn)
    return conn


class LoadTests(unittest.TestCase):
    def _exec_row(self, conn, exec_id="e1", name="q1"):
        conn.execute("INSERT INTO amc_executions (execution_id, instance_id, query_name, "
                     "sql_sha256, window_start, window_end, status, submitted_at) "
                     "VALUES (?,?,?,?,?,?,?,?)",
                     (exec_id, "inst", name, "sha-" + name, "L", "H", "SUCCEEDED", "t"))

    def test_load_replaces_the_window_and_adds_new_columns(self) -> None:
        conn = _conn()
        q = _query()
        self._exec_row(conn, "e1")
        amc.load_result(conn, q, "L", "H", "e1", ["a"], [(1,), (2,)])
        self._exec_row(conn, "e2")
        n = amc.load_result(conn, q, "L", "H", "e2", ["a", "b"], [(5, "x")])
        self.assertEqual(n, 1)
        rows = conn.execute("SELECT a, b, execution_id FROM amc_q1").fetchall()
        self.assertEqual(rows, [(5, "x", "e2")])
        self.assertEqual(conn.execute("SELECT rows_loaded FROM amc_executions "
                                      "WHERE execution_id='e2'").fetchone(), (1,))

    def test_other_windows_are_kept(self) -> None:
        conn = _conn()
        q = _query()
        self._exec_row(conn, "e1")
        amc.load_result(conn, q, "W1", "W1e", "e1", ["a"], [(1,)])
        amc.load_result(conn, q, "W2", "W2e", "e1", ["a"], [(2,)])
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM amc_q1").fetchone(), (2,))


class FakeClient:
    """Execution ids are <query>-e<n>, numbered per client; pass `first` so a
    second client in one test does not reuse an id (AMC never would)."""
    instance_id = "inst"

    def __init__(self, statuses=None, results=None, submit_error=None, first=1):
        self.statuses = statuses or {}          # exec id -> list of statuses
        self.results = results or {}            # exec id -> list of CSV texts
        self.submit_error = submit_error
        self.submitted: list[str] = []
        self.workflow_ids: list[str | None] = []
        self.saved: list[str] = []
        self.save_error = None
        self.sleeps = 0
        self._n = first - 1

    def save_workflow(self, q):
        if self.save_error:
            raise self.save_error
        self.saved.append(q.workflow_id)
        return "created"

    def submit(self, q, lo, hi, workflow_id=None):
        self.workflow_ids.append(workflow_id)
        if self.submit_error:
            raise self.submit_error
        self._n += 1
        eid = f"{q.name}-e{self._n}"
        self.submitted.append(q.name)
        return eid

    def status(self, eid):
        seq = self.statuses.get(eid, ["SUCCEEDED"])
        return (seq.pop(0) if len(seq) > 1 else seq[0]), ""

    def download(self, eid):
        return self.results.get(eid, ["a\n1\n"])

    def _sleep(self, _s):
        self.sleeps += 1


class RunTests(unittest.TestCase):
    def test_submits_polls_and_loads(self) -> None:
        conn = _conn()
        client = FakeClient(statuses={"q1-e1": ["PENDING", "RUNNING", "SUCCEEDED"]})
        out = amc.run(conn, client, [_query()], "L", "H", force=False,
                      wait_minutes=60, poll_seconds=0)
        self.assertEqual((out.loaded, out.rows, out.failures, out.pending), (1, 1, [], []))
        self.assertEqual(client.sleeps, 2)
        self.assertEqual(amc.status_for(out), ("ok", 0))
        row = conn.execute("SELECT status, rows_loaded, finished_at IS NOT NULL "
                           "FROM amc_executions").fetchone()
        self.assertEqual(row, ("SUCCEEDED", 1, 1))

    def test_loaded_window_is_skipped_unless_forced(self) -> None:
        conn = _conn()
        q = _query()
        amc.run(conn, FakeClient(), [q], "L", "H", force=False, wait_minutes=1, poll_seconds=0)
        again = FakeClient(first=2)
        out = amc.run(conn, again, [q], "L", "H", force=False, wait_minutes=1, poll_seconds=0)
        self.assertEqual((out.skipped, again.submitted), (1, []))
        forced = FakeClient(first=3)
        amc.run(conn, forced, [q], "L", "H", force=True, wait_minutes=1, poll_seconds=0)
        self.assertEqual(forced.submitted, ["q1"])

    def test_changed_sql_is_not_treated_as_loaded(self) -> None:
        conn = _conn()
        amc.run(conn, FakeClient(), [_query()], "L", "H", force=False,
                wait_minutes=1, poll_seconds=0)
        changed = FakeClient(first=2)
        amc.run(conn, changed, [amc.Query("q1", "", "SELECT 2 AS a", "sha-new")],
                "L", "H", force=False, wait_minutes=1, poll_seconds=0)
        self.assertEqual(changed.submitted, ["q1"])

    def test_timeout_leaves_pending_and_next_run_resumes_without_resubmitting(self) -> None:
        conn = _conn()
        ticks = iter([0, 0, 10_000, 10_000])
        client = FakeClient(statuses={"q1-e1": ["RUNNING"]})
        out = amc.run(conn, client, [_query()], "L", "H", force=False,
                      wait_minutes=1, poll_seconds=0, clock=lambda: next(ticks))
        self.assertEqual(len(out.pending), 1)
        self.assertEqual(amc.status_for(out), ("degraded", amc.EXIT_PAUSED))

        resumed = FakeClient(statuses={"q1-e1": ["SUCCEEDED"]})
        out2 = amc.run(conn, resumed, [_query()], "L", "H", force=False,
                       wait_minutes=1, poll_seconds=0)
        self.assertEqual(resumed.submitted, [])
        self.assertEqual((out2.loaded, out2.pending), (1, []))

    def test_pending_execution_from_an_earlier_window_is_still_loaded(self) -> None:
        conn = _conn()
        ticks = iter([0, 0, 10_000, 10_000])
        amc.run(conn, FakeClient(statuses={"q1-e1": ["RUNNING"]}), [_query()],
                "W1", "W1e", force=False, wait_minutes=1, poll_seconds=0,
                clock=lambda: next(ticks))
        # Next week: new window. The old execution finishes and lands under W1.
        later = FakeClient(statuses={"q1-e1": ["SUCCEEDED"]}, first=2)
        out = amc.run(conn, later, [_query()], "W2", "W2e", force=False,
                      wait_minutes=1, poll_seconds=0)
        self.assertEqual(later.submitted, ["q1"])
        self.assertEqual(out.loaded, 2)
        self.assertEqual(sorted(conn.execute(
            "SELECT window_start, execution_id FROM amc_q1").fetchall()),
            [("W1", "q1-e1"), ("W2", "q1-e2")])

    def test_lookback_query_is_submitted_and_stored_on_its_own_window(self) -> None:
        conn = _conn()
        seen = []

        class Recording(FakeClient):
            def submit(self, q, lo, hi, workflow_id=None):
                seen.append((q.name, lo, hi))
                return super().submit(q, lo, hi, workflow_id)

        yearly = amc.Query("yearly", "", "SELECT 1 AS a", "sha-y", 365)
        amc.run(conn, Recording(), [_query(), yearly], "2026-12-07T00:00:00",
                "2026-12-14T00:00:00", force=False, wait_minutes=1, poll_seconds=0)
        self.assertIn(("yearly", "2025-12-14T00:00:00", "2026-12-14T00:00:00"), seen)
        self.assertIn(("q1", "2026-12-07T00:00:00", "2026-12-14T00:00:00"), seen)
        self.assertEqual(conn.execute("SELECT window_start FROM amc_yearly").fetchone(),
                         ("2025-12-14T00:00:00",))
        again = Recording(first=5)
        out = amc.run(conn, again, [yearly], "2026-12-07T00:00:00", "2026-12-14T00:00:00",
                      force=False, wait_minutes=1, poll_seconds=0)
        self.assertEqual(out.skipped, 1)                 # same year: already loaded

    def test_one_failure_does_not_stop_the_others(self) -> None:
        conn = _conn()
        client = FakeClient(statuses={"bad-e1": ["FAILED"], "good-e2": ["SUCCEEDED"]})
        out = amc.run(conn, client, [_query("bad"), _query("good")], "L", "H",
                      force=False, wait_minutes=1, poll_seconds=0)
        self.assertEqual(out.loaded, 1)
        self.assertEqual(len(out.failures), 1)
        self.assertEqual(amc.status_for(out), ("degraded", 1))

    def test_all_failed_is_error(self) -> None:
        conn = _conn()
        client = FakeClient(submit_error=RuntimeError("HTTP 403"))
        out = amc.run(conn, client, [_query()], "L", "H", force=False,
                      wait_minutes=1, poll_seconds=0)
        self.assertEqual(amc.status_for(out), ("error", 1))

    def test_bad_result_is_a_failure_not_a_crash(self) -> None:
        conn = _conn()
        client = FakeClient(results={"q1-e1": ["window_start\n1\n"]})
        out = amc.run(conn, client, [_query()], "L", "H", force=False,
                      wait_minutes=1, poll_seconds=0)
        self.assertEqual((out.loaded, len(out.failures)), (0, 1))


class FakeResp:
    def __init__(self, status, body=None, content=None):
        self.status_code = status
        self._body = body if body is not None else {}
        self.content = content if content is not None else json.dumps(self._body).encode()
        self.text = self.content.decode("utf-8", "replace")

    def json(self):
        return self._body


class ClientTests(unittest.TestCase):
    def setUp(self) -> None:
        patcher = patch.dict(os.environ, {"AMAZON_ADS_CLIENT_ID": "cid"})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.tokens = 0

    def _token(self):
        self.tokens += 1
        return f"tok{self.tokens}"

    def _client(self):
        return amc.AmcClient("https://h", "inst", "ENTITY1", "MKT", token_fn=self._token,
                             sleep=lambda s: None)

    def test_submit_sends_nested_sql_and_amc_headers(self) -> None:
        calls = []

        def fake(method, url, **kw):
            calls.append((method, url, kw))
            return FakeResp(200, {"workflowExecutionId": "e9"})

        with patch.object(amc.net, "request", side_effect=fake):
            eid = self._client().submit(amc.Query("q", "", "SELECT 1", "s"),
                                        "2026-11-01T00:00:00", "2026-12-01T00:00:00")
        self.assertEqual(eid, "e9")
        method, url, kw = calls[0]
        self.assertEqual((method, url), ("POST", "https://h/amc/reporting/inst/workflowExecutions"))
        self.assertEqual(kw["json"]["workflow"], {"sqlQuery": "SELECT 1"})
        self.assertEqual(kw["json"]["timeWindowType"], "EXPLICIT")
        self.assertNotIn("ignoreDataGaps", kw["json"])
        h = kw["headers"]
        self.assertEqual(h["Amazon-Advertising-API-AdvertiserId"], "ENTITY1")
        self.assertEqual(h["Amazon-Advertising-API-MarketplaceId"], "MKT")
        self.assertNotIn("Amazon-Advertising-API-Scope", h)

    def test_401_refreshes_token_once(self) -> None:
        resps = iter([FakeResp(401), FakeResp(200, {"status": "RUNNING"})])
        seen = []

        def fake(method, url, **kw):
            seen.append(kw["headers"]["Authorization"])
            return next(resps)

        with patch.object(amc.net, "request", side_effect=fake):
            status, _ = self._client().status("e1")
        self.assertEqual(status, "RUNNING")
        self.assertEqual(seen, ["Bearer tok1", "Bearer tok2"])

    def test_415_retries_with_vendor_media_type(self) -> None:
        resps = iter([FakeResp(415), FakeResp(200, {"workflowExecutionId": "e1"})])
        types = []

        def fake(method, url, **kw):
            types.append(kw["headers"]["Content-Type"])
            return next(resps)

        with patch.object(amc.net, "request", side_effect=fake):
            self._client().submit(amc.Query("q", "", "SELECT 1", "s"), "a", "b")
        self.assertEqual(types, ["application/json",
                                 "application/vnd.amcworkflowexecutions.v1+json"])

    def test_error_status_raises(self) -> None:
        with patch.object(amc.net, "request", return_value=FakeResp(403, {"m": "no"})):
            with self.assertRaises(amc.AmcError):
                self._client().status("e1")

    def test_failed_status_keeps_the_response_as_reason(self) -> None:
        with patch.object(amc.net, "request",
                          return_value=FakeResp(200, {"status": "FAILED", "x": "why"})):
            status, reason = self._client().status("e1")
        self.assertEqual(status, "FAILED")
        self.assertIn("why", reason)

    def test_download_fetches_presigned_urls_without_ads_headers(self) -> None:
        calls = []

        def fake(method, url, **kw):
            calls.append((url, kw.get("headers")))
            if url.endswith("/downloadUrls"):
                return FakeResp(200, {"downloadUrls": ["https://s3/a", "https://s3/b"]})
            return FakeResp(200, content=b"a\n1\n")

        with patch.object(amc.net, "request", side_effect=fake):
            texts = self._client().download("e1")
        self.assertEqual(texts, ["a\n1\n", "a\n1\n"])
        self.assertIsNone(calls[1][1])
        self.assertIsNone(calls[2][1])


class MainTests(unittest.TestCase):
    def test_dry_run_needs_no_credentials_or_database(self) -> None:
        with patch.dict(os.environ, {}, clear=True), \
                patch.object(amc.warehouse_db, "init_db") as init:
            self.assertEqual(amc.main(["run", "--dry-run"]), 0)
        init.assert_not_called()

    def test_missing_env_exits_before_any_work(self) -> None:
        with patch.dict(os.environ, {}, clear=True), \
                patch.object(amc.warehouse_db, "init_db") as init:
            with self.assertRaises(SystemExit):
                amc.main(["run"])
        init.assert_not_called()


if __name__ == "__main__":
    unittest.main()


class WorkflowTests(unittest.TestCase):
    def test_runs_by_saved_name(self) -> None:
        conn = _conn()
        client = FakeClient()
        out = amc.run(conn, client, [_query()], "L", "H", force=False,
                      wait_minutes=60, poll_seconds=0)
        self.assertEqual(client.saved, ["wh_q1"])
        self.assertEqual(client.workflow_ids, ["wh_q1"])
        self.assertEqual(amc.status_for(out), ("ok", 0))

    def test_save_failure_runs_inline_and_degrades(self) -> None:
        conn = _conn()
        client = FakeClient()
        client.save_error = RuntimeError("HTTP 403")
        out = amc.run(conn, client, [_query()], "L", "H", force=False,
                      wait_minutes=60, poll_seconds=0)
        self.assertEqual(client.workflow_ids, [None])   # inline fallback
        self.assertEqual(out.loaded, 1)
        self.assertEqual(amc.status_for(out)[0], "degraded")

    def test_saved_sql_names_its_file(self) -> None:
        q = _query()
        self.assertEqual(q.workflow_id, "wh_q1")
        self.assertTrue(q.workflow_sql.startswith("/* warehouse amc_queries/q1.sql"))
        self.assertTrue(q.workflow_sql.endswith(q.sql))

    def test_description_cannot_close_the_comment(self) -> None:
        q = amc.Query("q1", "a */ b", "SELECT 1", "x")
        self.assertNotIn("*/ b", q.workflow_sql)


class SaveWorkflowClientTests(unittest.TestCase):
    def _client(self, existing):
        c = amc.AmcClient("https://h", "inst", "adv", "mkt", token_fn=lambda: "t")
        calls = []
        def fake_call(method, path, **kw):
            calls.append((method, path, kw.get("json")))
            if method == "GET":
                return None if existing is None else {"workflow": {"sqlQuery": existing}}
            return {}
        c._call = fake_call
        return c, calls

    def test_creates_when_missing(self) -> None:
        c, calls = self._client(None)
        self.assertEqual(c.save_workflow(_query()), "created")
        self.assertEqual(calls[-1][0], "POST")
        self.assertEqual(calls[-1][2]["workflowId"], "wh_q1")

    def test_unchanged_when_same(self) -> None:
        q = _query()
        c, calls = self._client(q.workflow_sql)
        self.assertEqual(c.save_workflow(q), "unchanged")
        self.assertEqual([m for m, _, _ in calls], ["GET"])

    def test_updates_when_different(self) -> None:
        c, calls = self._client("SELECT old")
        self.assertEqual(c.save_workflow(_query()), "updated")
        self.assertEqual(calls[-1][0], "PUT")
        self.assertTrue(calls[-1][1].endswith("/workflows/wh_q1"))


class PeriodsTests(unittest.TestCase):
    def _parse(self, header):
        import tempfile
        d = Path(tempfile.mkdtemp())
        f = d / "q.sql"
        f.write_text(header + "SELECT 1 AS a\n", encoding="utf-8")
        return amc.parse_query_file(f)

    def test_default_is_week(self) -> None:
        self.assertEqual(self._parse("").periods, ("week",))

    def test_parses_both(self) -> None:
        self.assertEqual(self._parse("-- periods: week, month\n").periods, ("week", "month"))

    def test_rejects_unknown(self) -> None:
        with self.assertRaises(ValueError):
            self._parse("-- periods: daily\n")

    def test_scheduled_run_filters_by_period(self) -> None:
        import contextlib, io, tempfile
        d = Path(tempfile.mkdtemp())
        (d / "w.sql").write_text("SELECT 1 AS a\n", encoding="utf-8")
        (d / "m.sql").write_text("-- periods: month\nSELECT 1 AS a\n", encoding="utf-8")
        buf = io.StringIO()
        with patch.object(amc, "QUERY_DIR", d), contextlib.redirect_stdout(buf):
            amc.main(["run", "--period", "month", "--dry-run"])
        self.assertIn("m -> amc_m", buf.getvalue())
        self.assertNotIn("w -> amc_w", buf.getvalue())


class MissingRulesTests(unittest.TestCase):
    def test_term_class_queries_are_skipped_without_a_rules_file(self) -> None:
        import contextlib, io, tempfile
        from warehouse import search_term_class as stc
        d = Path(tempfile.mkdtemp())
        (d / "plain.sql").write_text("SELECT 1 AS a\n", encoding="utf-8")
        (d / "classed.sql").write_text("SELECT {{term_class(t)}} AS c FROM x\n", encoding="utf-8")
        buf = io.StringIO()
        with patch.object(stc, "RULES_PATH", d / "missing.json"), contextlib.redirect_stdout(buf):
            stc.rules.cache_clear()
            names = [q.name for q in amc.load_queries(d)]
        self.assertEqual(names, ["plain"])
        self.assertIn("skipping 1 query", buf.getvalue())
        self.assertIn("classed", buf.getvalue())


class DeleteWorkflowTests(unittest.TestCase):
    def test_refuses_queries_that_are_not_ours(self) -> None:
        c = amc.AmcClient("https://h", "inst", "adv", "mkt", token_fn=lambda: "t")
        c._call = lambda *a, **k: self.fail("must not call AMC")
        with self.assertRaises(amc.AmcError):
            c.delete_workflow("someone_elses_query")


class BackfillTests(unittest.TestCase):
    def test_rejected_is_final(self) -> None:
        self.assertIn("REJECTED", amc.FAILED)

    def test_month_windows(self) -> None:
        w = amc.month_windows(date(2024, 1, 15), date(2024, 3, 31))
        self.assertEqual(w, [(date(2024, 1, 1), date(2024, 1, 31)),
                             (date(2024, 2, 1), date(2024, 2, 29)),
                             (date(2024, 3, 1), date(2024, 3, 31))])

    def test_plan_skips_loaded_and_respects_history(self) -> None:
        conn = _conn()
        full = amc.Query("full", "", "SELECT 1", "sha-f", None, ("week", "month"))
        short = amc.Query("short", "", "SELECT 1", "sha-s", None, ("month",), 1)
        lo, hi = amc.window_bounds(date(2026, 10, 1), date(2026, 10, 31))
        conn.execute("INSERT INTO amc_executions (execution_id, instance_id, query_name, "
                     "sql_sha256, window_start, window_end, status, submitted_at, loaded_at) "
                     "VALUES ('x', 'inst', 'full', 'sha-f', ?, ?, 'SUCCEEDED', 't', 't')", (lo, hi))
        plan = amc.backfill_plan(conn, "inst", [full, short], date(2026, 9, 1), date(2026, 12, 17))
        got = [(q.name, a[:7]) for q, a, _ in plan]
        # newest first; Oct for `full` already loaded; `short` keeps only the last month
        self.assertEqual(got, [("full", "2026-11"), ("short", "2026-11"), ("full", "2026-09")])

    def test_rejected_window_is_planned_again(self) -> None:
        conn = _conn()
        q = amc.Query("q", "", "SELECT 1", "sha-q", None, ("month",))
        lo, hi = amc.window_bounds(date(2026, 11, 1), date(2026, 11, 30))
        conn.execute("INSERT INTO amc_executions (execution_id, instance_id, query_name, "
                     "sql_sha256, window_start, window_end, status, submitted_at) "
                     "VALUES ('r', 'inst', 'q', 'sha-q', ?, ?, 'REJECTED', 't')", (lo, hi))
        plan = amc.backfill_plan(conn, "inst", [q], date(2026, 11, 1), date(2026, 12, 17))
        self.assertEqual(len(plan), 1)

    def test_submitted_today_counts_utc_day(self) -> None:
        from datetime import datetime, timezone
        conn = _conn()
        for eid, at in (("a", "2026-12-17T23:00:00+00:00"), ("b", "2026-12-18T00:30:00+00:00")):
            conn.execute("INSERT INTO amc_executions (execution_id, instance_id, query_name, "
                         "sql_sha256, window_start, window_end, status, submitted_at) "
                         "VALUES (?, 'inst', 'q', 's', 'l', 'h', 'SUBMITTED', ?)", (eid, at))
        now = datetime(2026, 12, 18, 5, tzinfo=timezone.utc)
        self.assertEqual(amc.submitted_today(conn, "inst", now), 1)

    def test_history_months_header(self) -> None:
        import tempfile
        f = Path(tempfile.mkdtemp()) / "q.sql"
        f.write_text("-- history_months: 12\nSELECT 1 AS a\n", encoding="utf-8")
        self.assertEqual(amc.parse_query_file(f).history_months, 12)


class ResumeOnlyTests(unittest.TestCase):
    def test_submit_false_only_polls_pending(self) -> None:
        conn = _conn()
        q = _query()
        conn.execute("INSERT INTO amc_executions (execution_id, instance_id, query_name, "
                     "sql_sha256, window_start, window_end, status, submitted_at) "
                     "VALUES ('old-1', 'inst', 'q1', 'sha-q1', 'L0', 'H0', 'RUNNING', 't')")
        client = FakeClient()
        out = amc.run(conn, client, [q], "L", "H", force=False, wait_minutes=60,
                      poll_seconds=0, submit=False)
        self.assertEqual(client.submitted, [])          # nothing new submitted
        self.assertEqual(out.loaded, 1)                 # the pending one loaded
