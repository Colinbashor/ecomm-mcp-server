"""Hermetic tests for warehouse/brand_analytics.py — no network, no real DB.

Covers: the Sun-Sat week validator/window builder, the FATAL-reason-from-
document lookup, the create/poll/download phases (create's 429 retry,
check_ba_report's PENDING/DONE/CANCELLED/FATAL mapping, fetch_ba_records'
records_key handling), run_ba_report's terminal-state dispatch
(DONE/CANCELLED/FATAL/timeout), the flat-memory streaming JSON reader
(top-level-array detection, chunk-boundary splitting, gzip vs. plain-text
bodies), await_ba_report's terminal-state dispatch, and the account switch
(SPAPI_BA_ACCOUNT: which token, which report types the vendor account refuses
up front, and where default ASINs come from).
"""
from __future__ import annotations

import gzip
import io
import os
import sqlite3
import unittest
from datetime import date
from unittest.mock import patch

from warehouse import brand_analytics as ba


class _FakeResp:
    def __init__(self, status: int = 200, payload: object | None = None, text: str = "",
                 content: bytes = b"") -> None:
        self.status_code = status
        self._payload = payload if payload is not None else {}
        self.text = text
        self.content = content

    def json(self) -> object:
        return self._payload


class SundaySaturdayTests(unittest.TestCase):
    def test_valid_sunday_returns_full_week_window(self) -> None:
        start, end = ba.sunday_saturday(date(2026, 7, 19))  # a Sunday
        self.assertEqual(start, "2026-07-19T00:00:00Z")
        self.assertEqual(end, "2026-07-25T23:59:59Z")

    def test_non_sunday_raises(self) -> None:
        with self.assertRaises(ValueError):
            ba.sunday_saturday(date(2026, 7, 20))  # a Monday


class WindowTests(unittest.TestCase):
    def test_week_period_delegates_to_sunday_saturday(self) -> None:
        start, end = ba._window("WEEK", date(2026, 7, 19), None, None)
        self.assertEqual(start, "2026-07-19T00:00:00Z")

    def test_week_period_without_sunday_raises(self) -> None:
        with self.assertRaises(ValueError):
            ba._window("WEEK", None, None, None)

    def test_month_period_uses_given_bounds(self) -> None:
        start, end = ba._window("MONTH", None, date(2026, 6, 1), date(2026, 6, 30))
        self.assertEqual(start, "2026-06-01T00:00:00Z")
        self.assertEqual(end, "2026-06-30T23:59:59Z")

    def test_month_period_missing_bounds_raises(self) -> None:
        with self.assertRaises(ValueError):
            ba._window("MONTH", None, None, None)


class FatalReasonTests(unittest.TestCase):
    def test_no_document_id_gives_generic_message(self) -> None:
        msg = ba._fatal_reason("https://host", {"processingStatus": "FATAL"})
        self.assertIn("FATAL with no document", msg)

    def test_downloads_document_and_surfaces_error_details(self) -> None:
        with patch.object(ba, "_download_json", return_value={"errorDetails": [{"message": "bad asin"}]}):
            msg = ba._fatal_reason("https://host", {"reportDocumentId": "doc1"})
        self.assertIn("bad asin", msg)

    def test_download_failure_is_reported_not_raised(self) -> None:
        with patch.object(ba, "_download_json", side_effect=RuntimeError("boom")):
            msg = ba._fatal_reason("https://host", {"reportDocumentId": "doc1"})
        self.assertIn("could not read error document", msg)


class CreateBaReportTests(unittest.TestCase):
    def setUp(self) -> None:
        os.environ["SPAPI_MARKETPLACE_ID"] = "ATVPDKIKX0DER"
        os.environ["SPAPI_REGION"] = "NA"
        self._token_patch = patch.object(ba, "_access_token", return_value="tok")
        self._token_patch.start()

    def tearDown(self) -> None:
        self._token_patch.stop()

    def test_returns_report_id_on_success(self) -> None:
        with patch.object(ba, "requests") as fake_requests:
            fake_requests.post.return_value = _FakeResp(200, {"reportId": "r1"})
            rid = ba.create_ba_report("SOME_REPORT", date(2026, 7, 19), {"reportPeriod": "WEEK"})
        self.assertEqual(rid, "r1")

    def test_retries_on_429_then_succeeds(self) -> None:
        with patch.object(ba, "requests") as fake_requests, patch.object(ba.time, "sleep"):
            fake_requests.post.side_effect = [
                _FakeResp(429), _FakeResp(200, {"reportId": "r2"}),
            ]
            rid = ba.create_ba_report("SOME_REPORT", date(2026, 7, 19))
        self.assertEqual(rid, "r2")

    def test_non_200_202_raises(self) -> None:
        with patch.object(ba, "requests") as fake_requests:
            fake_requests.post.return_value = _FakeResp(400, text="bad request")
            with self.assertRaises(RuntimeError):
                ba.create_ba_report("SOME_REPORT", date(2026, 7, 19))


class CheckBaReportTests(unittest.TestCase):
    def setUp(self) -> None:
        os.environ["SPAPI_MARKETPLACE_ID"] = "ATVPDKIKX0DER"
        os.environ["SPAPI_REGION"] = "NA"
        self._token_patch = patch.object(ba, "_access_token", return_value="tok")
        self._token_patch.start()

    def tearDown(self) -> None:
        self._token_patch.stop()

    def test_done_returns_document_id(self) -> None:
        with patch.object(ba, "requests") as fake_requests:
            fake_requests.get.return_value = _FakeResp(
                200, {"processingStatus": "DONE", "reportDocumentId": "doc1"})
            status, payload = ba.check_ba_report("r1")
        self.assertEqual((status, payload), ("DONE", "doc1"))

    def test_cancelled_returns_none_payload(self) -> None:
        with patch.object(ba, "requests") as fake_requests:
            fake_requests.get.return_value = _FakeResp(200, {"processingStatus": "CANCELLED"})
            status, payload = ba.check_ba_report("r1")
        self.assertEqual((status, payload), ("CANCELLED", None))

    def test_fatal_returns_reason(self) -> None:
        with patch.object(ba, "requests") as fake_requests, \
             patch.object(ba, "_fatal_reason", return_value="asin required"):
            fake_requests.get.return_value = _FakeResp(200, {"processingStatus": "FATAL"})
            status, payload = ba.check_ba_report("r1")
        self.assertEqual((status, payload), ("FATAL", "asin required"))

    def test_in_progress_is_pending(self) -> None:
        with patch.object(ba, "requests") as fake_requests:
            fake_requests.get.return_value = _FakeResp(200, {"processingStatus": "IN_PROGRESS"})
            status, payload = ba.check_ba_report("r1")
        self.assertEqual((status, payload), ("PENDING", None))

    def test_transient_request_exception_is_pending(self) -> None:
        import requests as real_requests
        with patch.object(ba, "requests") as fake_requests:
            fake_requests.RequestException = real_requests.RequestException
            fake_requests.get.side_effect = real_requests.RequestException("boom")
            status, payload = ba.check_ba_report("r1")
        self.assertEqual((status, payload), ("PENDING", None))


class FetchBaRecordsTests(unittest.TestCase):
    def test_explicit_records_key(self) -> None:
        with patch.object(ba, "_download_json", return_value={"dataByAsin": [1, 2], "other": "x"}):
            self.assertEqual(ba.fetch_ba_records("doc1", "dataByAsin"), [1, 2])

    def test_missing_records_key_returns_empty_list(self) -> None:
        with patch.object(ba, "_download_json", return_value={"dataByAsin": None}):
            self.assertEqual(ba.fetch_ba_records("doc1", "dataByAsin"), [])

    def test_auto_detect_first_list_valued_key(self) -> None:
        with patch.object(ba, "_download_json",
                          return_value={"reportSpecification": {}, "dataByAsin": [{"a": 1}]}):
            self.assertEqual(ba.fetch_ba_records("doc1"), [{"a": 1}])

    def test_auto_detect_no_list_returns_empty(self) -> None:
        with patch.object(ba, "_download_json", return_value={"reportSpecification": {}}):
            self.assertEqual(ba.fetch_ba_records("doc1"), [])


class RunBaReportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.sleep_patch = patch.object(ba.time, "sleep")
        self.sleep_patch.start()
        self.addCleanup(self.sleep_patch.stop)

    def test_done_returns_records(self) -> None:
        with patch.object(ba, "create_ba_report", return_value="r1"), \
             patch.object(ba, "check_ba_report", return_value=("DONE", "doc1")), \
             patch.object(ba, "fetch_ba_records", return_value=[{"asin": "B1"}]):
            recs = ba.run_ba_report("SOME_REPORT", date(2026, 7, 19), {"reportPeriod": "WEEK"})
        self.assertEqual(recs, [{"asin": "B1"}])

    def test_cancelled_raises_ba_report_cancelled(self) -> None:
        with patch.object(ba, "create_ba_report", return_value="r1"), \
             patch.object(ba, "check_ba_report", return_value=("CANCELLED", None)):
            with self.assertRaises(ba.BAReportCancelled):
                ba.run_ba_report("SOME_REPORT", date(2026, 7, 19))

    def test_fatal_raises_ba_report_fatal_with_reason(self) -> None:
        with patch.object(ba, "create_ba_report", return_value="r1"), \
             patch.object(ba, "check_ba_report", return_value=("FATAL", "asin required")):
            with self.assertRaises(ba.BAReportFatal) as cm:
                ba.run_ba_report("SOME_REPORT", date(2026, 7, 19))
        self.assertIn("asin required", str(cm.exception))

    def test_pending_forever_times_out(self) -> None:
        # Force the deadline to already be in the past so the loop body never
        # executes and we hit the TimeoutError immediately (no real sleeping).
        with patch.object(ba, "create_ba_report", return_value="r1"), \
             patch.object(ba, "check_ba_report", return_value=("PENDING", None)), \
             patch.object(ba.time, "time", side_effect=[0.0, 100.0]):
            with self.assertRaises(TimeoutError):
                ba.run_ba_report("SOME_REPORT", date(2026, 7, 19), timeout_min=1)


class IterJsonArrayObjectsTests(unittest.TestCase):
    def test_skips_a_nested_array_and_yields_the_top_level_one(self) -> None:
        # marketplaceIds is a nested array at depth 2 -- the parser must not
        # mistake its '[' for the top-level data array's.
        doc = io.StringIO(
            '{"reportSpecification": {"marketplaceIds": ["A", "B"]}, '
            '"dataByAsin": [{"asin": "X"}, {"asin": "Y"}]}'
        )
        self.assertEqual(list(ba._iter_json_array_objects(doc)), [{"asin": "X"}, {"asin": "Y"}])

    def test_handles_records_split_across_read_chunks(self) -> None:
        doc = io.StringIO('{"data": [{"a": 1}, {"a": 2}, {"a": 3}]}')
        # A tiny chunk size forces many partial reads mid-record.
        self.assertEqual(
            list(ba._iter_json_array_objects(doc, chunk_chars=5)),
            [{"a": 1}, {"a": 2}, {"a": 3}],
        )

    def test_empty_array_yields_nothing(self) -> None:
        doc = io.StringIO('{"data": []}')
        self.assertEqual(list(ba._iter_json_array_objects(doc)), [])

    def test_no_array_at_all_yields_nothing(self) -> None:
        doc = io.StringIO('{"reportSpecification": {"marketplaceIds": ["A"]}}')
        self.assertEqual(list(ba._iter_json_array_objects(doc)), [])


class StreamBaRecordsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._token_patch = patch.object(ba, "_access_token", return_value="tok")
        self._token_patch.start()
        self.addCleanup(self._token_patch.stop)

    def test_streams_a_plain_text_document(self) -> None:
        body = b'{"data": [{"asin": "X"}, {"asin": "Y"}]}'

        class _StreamResp:
            status_code = 200

            def json(self):
                return {"url": "https://example.com/doc.json"}

            def raise_for_status(self):
                pass

            def iter_content(self, chunk_size):
                yield body

        with patch.object(ba, "_host", return_value="https://host"), \
             patch.object(ba, "requests") as fake_requests:
            fake_requests.get.side_effect = [_StreamResp(), _StreamResp()]
            records = list(ba.stream_ba_records("doc1"))
        self.assertEqual(records, [{"asin": "X"}, {"asin": "Y"}])

    def test_streams_a_gzip_compressed_document(self) -> None:
        raw = b'{"data": [{"asin": "Z"}]}'
        compressed = gzip.compress(raw)

        class _MetaResp:
            status_code = 200

            def json(self):
                return {"url": "https://example.com/doc.json.gz"}

            def raise_for_status(self):
                pass

        class _StreamResp:
            status_code = 200

            def raise_for_status(self):
                pass

            def iter_content(self, chunk_size):
                # Split the gzip payload across two chunks to exercise the
                # buffered-reader chunk boundary.
                yield compressed[:len(compressed) // 2]
                yield compressed[len(compressed) // 2:]

        with patch.object(ba, "_host", return_value="https://host"), \
             patch.object(ba, "requests") as fake_requests:
            fake_requests.get.side_effect = [_MetaResp(), _StreamResp()]
            records = list(ba.stream_ba_records("doc1"))
        self.assertEqual(records, [{"asin": "Z"}])


    def test_waits_out_a_throttled_document_lookup(self) -> None:
        class _Resp:
            def __init__(self, code, payload=None, body=b""):
                self.status_code, self.payload, self.body = code, payload, body

            def json(self):
                return self.payload

            def raise_for_status(self):
                if self.status_code >= 400:
                    raise RuntimeError(self.status_code)

            def iter_content(self, chunk_size):
                yield self.body

        throttled = _Resp(429, {"errors": [{"code": "QuotaExceeded"}]})
        meta = _Resp(200, {"url": "https://example.com/doc.json"})
        stream = _Resp(200, body=b'{"data": [{"asin": "Q"}]}')
        with patch.object(ba, "_host", return_value="https://host"), \
             patch.object(ba, "_access_token", return_value="t"), \
             patch.object(ba.time, "sleep") as slept, \
             patch.object(ba, "requests") as fake_requests:
            fake_requests.get.side_effect = [throttled, throttled, meta, stream]
            records = list(ba.stream_ba_records("doc1"))
        self.assertEqual(records, [{"asin": "Q"}])
        self.assertEqual(slept.call_count, 2)

    def test_a_document_without_url_is_a_clear_error(self) -> None:
        class _Resp:
            status_code = 200

            def json(self):
                return {"reportDocumentId": "doc1"}

            def raise_for_status(self):
                pass

        with patch.object(ba, "_host", return_value="https://host"), \
             patch.object(ba, "_access_token", return_value="t"), \
             patch.object(ba, "requests") as fake_requests:
            fake_requests.get.return_value = _Resp()
            with self.assertRaisesRegex(RuntimeError, "has no url"):
                list(ba.stream_ba_records("doc1"))


class AwaitBaReportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.sleep_patch = patch.object(ba.time, "sleep")
        self.sleep_patch.start()
        self.addCleanup(self.sleep_patch.stop)

    def test_done_returns_document_id(self) -> None:
        with patch.object(ba, "check_ba_report", return_value=("DONE", "doc1")):
            self.assertEqual(ba.await_ba_report("r1"), "doc1")

    def test_cancelled_raises(self) -> None:
        with patch.object(ba, "check_ba_report", return_value=("CANCELLED", None)):
            with self.assertRaises(ba.BAReportCancelled):
                ba.await_ba_report("r1")

    def test_fatal_raises_with_reason(self) -> None:
        with patch.object(ba, "check_ba_report", return_value=("FATAL", "boom")):
            with self.assertRaises(ba.BAReportFatal) as cm:
                ba.await_ba_report("r1")
        self.assertIn("boom", str(cm.exception))

    def test_pending_forever_times_out(self) -> None:
        with patch.object(ba, "check_ba_report", return_value=("PENDING", None)), \
             patch.object(ba.time, "time", side_effect=[0.0, 100.0]):
            with self.assertRaises(TimeoutError):
                ba.await_ba_report("r1", timeout_min=1)

class AccountTests(unittest.TestCase):
    """SPAPI_BA_ACCOUNT picks the token; seller is the default."""

    SQP = "GET_BRAND_ANALYTICS_SEARCH_QUERY_PERFORMANCE_REPORT"
    SCP = "GET_BRAND_ANALYTICS_SEARCH_CATALOG_PERFORMANCE_REPORT"
    TERMS = "GET_BRAND_ANALYTICS_SEARCH_TERMS_REPORT"

    def _env(self, value: str | None):
        env = {k: v for k, v in os.environ.items() if k != ba.ACCOUNT_ENV}
        if value is not None:
            env[ba.ACCOUNT_ENV] = value
        return patch.dict(os.environ, env, clear=True)

    def test_unset_means_seller(self) -> None:
        with self._env(None):
            self.assertEqual(ba.account(), "seller")

    def test_blank_means_seller_and_value_is_case_insensitive(self) -> None:
        with self._env(""):
            self.assertEqual(ba.account(), "seller")
        with self._env(" Vendor "):
            self.assertEqual(ba.account(), "vendor")

    def test_unknown_value_raises(self) -> None:
        with self._env("both"), self.assertRaises(ValueError):
            ba.account()

    def test_vendor_token_used_on_vendor_account(self) -> None:
        with self._env("vendor"), \
             patch.object(ba.amazon_vendor, "access_token", return_value="V") as v, \
             patch.object(ba.amazon_orders, "_access_token", return_value="S") as s:
            self.assertEqual(ba._access_token(), "V")
        v.assert_called_once()
        s.assert_not_called()

    def test_seller_token_used_on_seller_account(self) -> None:
        with self._env("seller"), \
             patch.object(ba.amazon_vendor, "access_token", return_value="V") as v, \
             patch.object(ba.amazon_orders, "_access_token", return_value="S"):
            self.assertEqual(ba._access_token(), "S")
        v.assert_not_called()

    def test_vendor_refuses_sqp_and_search_catalog_only(self) -> None:
        with self._env("vendor"):
            self.assertFalse(ba.available(self.SQP))
            self.assertFalse(ba.available(self.SCP))
            self.assertTrue(ba.available(self.TERMS))
        with self._env("seller"):
            self.assertTrue(ba.available(self.SQP))
            self.assertTrue(ba.available(self.SCP))

    def test_create_refuses_unavailable_report_without_any_request(self) -> None:
        with self._env("vendor"), patch.object(ba.requests, "post") as post, \
             patch.object(ba, "_access_token") as tok:
            with self.assertRaises(ba.BAReportFatal) as cm:
                ba.create_ba_report(self.SQP, date(2026, 11, 29))
        self.assertIn("not available to vendors", str(cm.exception))
        post.assert_not_called()
        tok.assert_not_called()


class DefaultAsinsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.conn = sqlite3.connect(":memory:")

    def tearDown(self) -> None:
        self.conn.close()

    def test_vendor_reads_vendor_catalog(self) -> None:
        self.conn.execute("CREATE TABLE amazon_vendor_catalog (asin TEXT PRIMARY KEY)")
        self.conn.executemany("INSERT INTO amazon_vendor_catalog VALUES (?)",
                              [("B2",), ("B1",), ("",)])
        with patch.dict(os.environ, {ba.ACCOUNT_ENV: "vendor"}):
            self.assertEqual(ba.default_asins(self.conn), ["B1", "B2"])

    def test_vendor_without_catalog_table_is_empty(self) -> None:
        with patch.dict(os.environ, {ba.ACCOUNT_ENV: "vendor"}):
            self.assertEqual(ba.default_asins(self.conn), [])

    def test_seller_uses_rank_sync_fallback(self) -> None:
        with patch.dict(os.environ, {ba.ACCOUNT_ENV: "seller"}), \
             patch("amazon_rank_sync.fallback_asins", return_value=["SKU1"]):
            self.assertEqual(ba.default_asins(self.conn), ["SKU1"])


if __name__ == "__main__":
    unittest.main()
