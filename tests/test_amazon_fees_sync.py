"""Hermetic tests for amazon_fees_sync.py — no network, no real DB file.

Covers: schema creation, the header-driven TSV parser (`_rows`, including BOM
and quoted headers), the money/int coercion helpers ("--" and thousands
separators), each report's row-shaping parser, the MCF composite
merchant-order-id split, the CANCELLED-window / per-report-failure
handling in `sync()`, the coverage self-heal, pending report ids and
`collect()`, and the reimbursements widen-and-trim retry.
"""
from __future__ import annotations

import os
import sqlite3
import unittest
from datetime import date
from unittest.mock import patch

import amazon_fees_sync as fees


def _tsv(header: list[str], *data_rows: list[str]) -> str:
    lines = ["\t".join(header)]
    lines += ["\t".join(r) for r in data_rows]
    return "\n".join(lines) + "\n"


class SchemaTests(unittest.TestCase):
    def test_ensure_schema_creates_all_tables(self) -> None:
        conn = sqlite3.connect(":memory:")
        fees.ensure_schema(conn)
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        for t in ("amazon_fee_preview", "amazon_fba_storage_fees",
                  "amazon_fba_reimbursements", "amazon_fba_promotions",
                  "amazon_fulfilled_shipments", "amazon_fees_coverage"):
            self.assertIn(t, tables)


class RowsParserTests(unittest.TestCase):
    def test_bom_and_quoted_header_normalized(self) -> None:
        text = "﻿\"SKU\"\t\"ASIN\"\nabc\tB000001\n"
        rows = list(fees._rows(text))
        self.assertEqual(rows, [{"sku": "abc", "asin": "B000001"}])

    def test_blank_rows_skipped(self) -> None:
        text = "sku\tasin\nabc\tB1\n\t\n"
        rows = list(fees._rows(text))
        self.assertEqual(len(rows), 1)

    def test_empty_text_yields_nothing(self) -> None:
        self.assertEqual(list(fees._rows("")), [])


class NumericHelperTests(unittest.TestCase):
    def test_double_dash_is_zero(self) -> None:
        self.assertEqual(fees._num("--"), 0.0)

    def test_currency_and_thousands_separators_stripped(self) -> None:
        self.assertEqual(fees._num("$1,234.56"), 1234.56)

    def test_none_and_empty_are_zero(self) -> None:
        self.assertEqual(fees._num(None), 0.0)
        self.assertEqual(fees._num(""), 0.0)

    def test_garbage_string_is_zero_not_a_crash(self) -> None:
        self.assertEqual(fees._num("N/A"), 0.0)

    def test_int_rounds(self) -> None:
        self.assertEqual(fees._int("3.7"), 4)


class ParseFeePreviewTests(unittest.TestCase):
    def test_row_shape(self) -> None:
        text = _tsv(
            ["sku", "fnsku", "asin", "product-name", "your-price", "sales-price",
             "estimated-fee-total", "estimated-referral-fee-per-unit",
             "expected-fulfillment-fee-per-unit", "currency"],
            ["SKU1", "FN1", "B1", "Widget", "19.99", "19.99", "5.25", "3.00", "2.25", "USD"],
        )
        conn = sqlite3.connect(":memory:")
        fees.ensure_schema(conn)
        n = fees.parse_fee_preview(conn, text, "stamp1", snapshot_date="2026-08-01")
        self.assertEqual(n, 1)
        row = conn.execute("SELECT sku, estimated_fee_total FROM amazon_fee_preview").fetchone()
        self.assertEqual(row, ("SKU1", 5.25))

    def test_rows_without_sku_are_skipped(self) -> None:
        text = _tsv(["sku", "asin"], ["", "B1"])
        conn = sqlite3.connect(":memory:")
        fees.ensure_schema(conn)
        n = fees.parse_fee_preview(conn, text, "s", snapshot_date="2026-08-01")
        self.assertEqual(n, 0)


class ParseShipmentsTests(unittest.TestCase):
    def test_mcf_order_name_parsed_from_composite_id(self) -> None:
        self.assertEqual(fees._mcf_order_name("Shopify SO1001 1000000000001"), "SO1001")

    def test_non_mcf_id_returns_none(self) -> None:
        self.assertIsNone(fees._mcf_order_name("112-1234567-1234567"))

    def test_shipment_row_written_with_named_columns(self) -> None:
        text = _tsv(
            ["shipment-item-id", "shipment-date", "purchase-date", "amazon-order-id",
             "shipment-id", "sku", "quantity-shipped", "item-price",
             "item-promotion-discount", "ship-promotion-discount", "currency",
             "sales-channel", "merchant-order-id"],
            ["SII1", "2026-08-01", "2026-07-30", "112-1", "SHIP1", "SKU1", "2",
             "39.98", "0", "0", "USD", "Non-Amazon", "Shopify SO1001 1000000000001"],
        )
        conn = sqlite3.connect(":memory:")
        fees.ensure_schema(conn)
        n = fees.parse_shipments(conn, text, "stamp", snapshot_date="2026-08-01")
        self.assertEqual(n, 1)
        row = conn.execute(
            "SELECT sales_channel, shopify_order_name, quantity FROM amazon_fulfilled_shipments"
        ).fetchone()
        self.assertEqual(row, ("Non-Amazon", "SO1001", 2))


class SyncTests(unittest.TestCase):
    def setUp(self) -> None:
        os.environ["SPAPI_MARKETPLACE_ID"] = "ATVPDKIKX0DER"
        os.environ["SPAPI_REGION"] = "NA"

    def test_cancelled_window_is_not_an_error(self) -> None:
        conn = sqlite3.connect(":memory:")
        fees.ensure_schema(conn)
        with patch.object(fees, "_create_and_download", return_value=None):
            total, errors = fees.sync(conn, date(2026, 8, 3), ["fee_preview"])
        self.assertEqual(total, 0)
        self.assertEqual(errors, [])

    def test_one_failing_report_does_not_kill_the_others(self) -> None:
        conn = sqlite3.connect(":memory:")
        fees.ensure_schema(conn)
        good_text = _tsv(["sku"], ["SKU1"])

        def fake(host, report_type, start, end):
            if report_type == fees.REPORTS["storage"][0]:
                raise RuntimeError("boom")
            return good_text

        with patch.object(fees, "_create_and_download", side_effect=fake):
            total, errors = fees.sync(conn, date(2026, 8, 3), ["fee_preview", "storage"])
        self.assertEqual(total, 1)  # fee_preview still wrote its row
        self.assertEqual(len(errors), 1)
        self.assertIn("storage", errors[0])

    def test_require_env_reports_missing_vars(self) -> None:
        saved = {k: os.environ.pop(k, None) for k in fees.REQUIRED_ENV}
        try:
            with self.assertRaises(SystemExit) as cm:
                fees.require_env()
            self.assertIn("SPAPI_REFRESH_TOKEN", str(cm.exception))
        finally:
            for k, v in saved.items():
                if v is not None:
                    os.environ[k] = v


class _FeesDB(unittest.TestCase):
    """An in-memory warehouse with the fees schema and coverage helpers."""

    def setUp(self) -> None:
        os.environ["SPAPI_MARKETPLACE_ID"] = "ATVPDKIKX0DER"
        os.environ["SPAPI_REGION"] = "NA"
        self.conn = sqlite3.connect(":memory:")
        fees.ensure_schema(self.conn)

    def _cov(self, report: str, week: str):
        return self.conn.execute(
            "SELECT status, rows_written, attempts FROM amazon_fees_coverage "
            "WHERE report=? AND week_start=?", (report, week)).fetchone()

    def _record(self, week: str, status: str, times: int = 1, report: str = "shipments") -> None:
        for _ in range(times):
            fees.record_coverage(self.conn, report, week, week, status, 0, None, "t")

    def _shipments_tsv(self, sii: str) -> str:
        return _tsv(["shipment-item-id", "shipment-date", "quantity-shipped", "item-price"],
                    [sii, "2026-09-01T10:00:00+00:00", "1", "50"])


class CoverageAndHealTests(_FeesDB):
    """A timed-out week-mode report used to lose its week for good: each run
    asked for one week and nothing re-asked. Coverage records what was asked;
    the heal re-asks recent FAILED weeks, never weeks that merely lack rows."""

    def test_attempts_accumulate_and_status_is_overwritten(self) -> None:
        fees.record_coverage(self.conn, "shipments", "2026-08-31", "2026-09-06",
                             "failed", 0, "timeout", "t1")
        fees.record_coverage(self.conn, "shipments", "2026-08-31", "2026-09-06",
                             "complete", 12, None, "t2")
        self.assertEqual(self._cov("shipments", "2026-08-31"), ("complete", 12, 2))

    def test_heal_picks_only_recent_failed_weeks_under_the_attempt_cap(self) -> None:
        self._record("2026-08-24", "failed")                          # outside lookback
        self._record("2026-09-14", "failed")                          # heal
        self._record("2026-09-21", "complete")                        # fine
        self._record("2026-09-28", "empty")                           # measured empty
        self._record("2026-10-05", "failed", fees.MAX_HEAL_ATTEMPTS)  # gave up
        self._record("2026-10-12", "failed")                          # current week
        self._record("2026-09-21", "failed", report="promotions")     # other report
        got = fees.heal_weeks(self.conn, "shipments", date(2026, 10, 12))
        self.assertEqual(got, [date(2026, 9, 14)])

    def test_missing_coverage_row_is_never_healed(self) -> None:
        self.assertEqual(fees.heal_weeks(self.conn, "shipments", date(2026, 10, 12)), [])

    def test_failed_week_is_re_requested_on_the_next_run(self) -> None:
        with patch.object(fees, "_create_and_download",
                          side_effect=TimeoutError("did not finish")):
            total, errors = fees.sync(self.conn, date(2026, 8, 31), ["shipments"])
        self.assertEqual((total, len(errors)), (0, 1))
        self.assertEqual(self._cov("shipments", "2026-08-31"), ("failed", 0, 1))

        calls: list[str] = []

        def ok(host, rt, ws, we):
            calls.append(ws)
            return self._shipments_tsv(f"S-{ws}")

        with patch.object(fees, "_create_and_download", side_effect=ok):
            total, errors = fees.sync(self.conn, date(2026, 9, 7), ["shipments"])
        self.assertEqual(calls, ["2026-08-31", "2026-09-07"])  # heal first, then current
        self.assertEqual((total, errors), (2, []))
        self.assertEqual(self._cov("shipments", "2026-08-31"), ("complete", 1, 2))

    def test_no_heal_requests_only_the_target_week(self) -> None:
        self._record("2026-08-31", "failed")
        calls: list[str] = []
        with patch.object(fees, "_create_and_download",
                          side_effect=lambda h, rt, ws, we: calls.append(ws)):
            fees.sync(self.conn, date(2026, 9, 7), ["shipments"], heal=False)
        self.assertEqual(calls, ["2026-09-07"])
        self.assertEqual(self._cov("shipments", "2026-09-07"), ("empty", 0, 1))

    def test_complete_week_costs_no_extra_request(self) -> None:
        calls: list[str] = []

        def ok(host, rt, ws, we):
            calls.append(ws)
            return self._shipments_tsv(f"S-{ws}")

        with patch.object(fees, "_create_and_download", side_effect=ok):
            fees.sync(self.conn, date(2026, 9, 7), ["shipments"])
            fees.sync(self.conn, date(2026, 9, 14), ["shipments"])
        self.assertEqual(calls, ["2026-09-07", "2026-09-14"])


class PendingReportTests(_FeesDB):
    """A report we stopped waiting for is still in Amazon's queue. It is kept
    `pending` with its id and polled; asking again only queues a duplicate."""

    def _pending(self):
        return self.conn.execute(
            "SELECT week_start, status, report_id, attempts FROM amazon_fees_coverage "
            "ORDER BY week_start").fetchall()

    @staticmethod
    def _queued(host, rt, ws, we, report_id=None, wait_min=None):
        raise fees.ReportStillQueued(rt, "RPT-1", 60)

    def _leave_pending(self, week: date = date(2026, 3, 2)) -> None:
        with patch.object(fees, "_create_and_download", side_effect=self._queued):
            total, errors = fees.sync(self.conn, week, ["shipments"])
        self.assertEqual((total, len(errors)), (0, 1))

    def test_timeout_records_pending_with_the_report_id(self) -> None:
        self._leave_pending()
        self.assertEqual(self._pending(), [("2026-03-02", "pending", "RPT-1", 1)])

    def test_collect_polls_the_id_and_never_requests(self) -> None:
        self._leave_pending()
        seen = []

        def poll(host, rt, ws, we, report_id=None, wait_min=None):
            seen.append((ws, report_id, wait_min))
            return self._shipments_tsv("S-1")

        with patch.object(fees, "_create_and_download", side_effect=poll):
            pending, total, errors = fees.collect(self.conn, date(2026, 3, 2), ["shipments"])
        self.assertEqual((pending, total, errors), (1, 1, []))
        self.assertEqual(seen, [("2026-03-02", "RPT-1", fees.COLLECT_WAIT_MIN)])
        self.assertEqual(self._pending(), [("2026-03-02", "complete", None, 2)])

    def test_collect_still_queued_keeps_the_id(self) -> None:
        self._leave_pending()
        with patch.object(fees, "_create_and_download", side_effect=self._queued):
            pending, total, errors = fees.collect(self.conn, date(2026, 3, 2), ["shipments"])
        self.assertEqual((pending, total, len(errors)), (1, 0, 1))
        self.assertEqual(self._pending(), [("2026-03-02", "pending", "RPT-1", 2)])

    def test_collect_with_nothing_pending_makes_no_call(self) -> None:
        def boom(*a, **k):
            raise AssertionError("collect must not call Amazon when nothing is pending")

        with patch.object(fees, "_create_and_download", side_effect=boom):
            self.assertEqual(fees.collect(self.conn, date(2026, 3, 2), ["shipments"]),
                             (0, 0, []))

    def test_heal_polls_a_pending_id_instead_of_requesting_again(self) -> None:
        self._leave_pending()
        calls = []

        def fake(host, rt, ws, we, report_id=None, wait_min=None):
            calls.append((ws, report_id))
            return self._shipments_tsv(f"S-{ws}")

        with patch.object(fees, "_create_and_download", side_effect=fake):
            fees.sync(self.conn, date(2026, 3, 9), ["shipments"])
        self.assertEqual(calls, [("2026-03-02", "RPT-1"), ("2026-03-09", None)])

    def test_pending_report_that_ended_fatal_is_requested_afresh(self) -> None:
        self._leave_pending()
        calls = []

        def fake(host, rt, ws, we, report_id=None, wait_min=None):
            calls.append((ws, report_id))
            if report_id:
                raise fees.ReportFatal("FATAL")
            return self._shipments_tsv(f"S-{ws}")

        with patch.object(fees, "_create_and_download", side_effect=fake):
            total, errors = fees.sync(self.conn, date(2026, 3, 9), ["shipments"])
        self.assertEqual(errors, [])
        self.assertEqual(calls, [("2026-03-02", "RPT-1"), ("2026-03-02", None),
                                 ("2026-03-09", None)])
        self.assertEqual([r[:3] for r in self._pending()],
                         [("2026-03-02", "complete", None), ("2026-03-09", "complete", None)])


class ReimbursementsFatalTests(_FeesDB):
    """Amazon can FATAL a reimbursements request whose start DATE matches a
    report it built for the account a few hours earlier. One retry from the day
    before, trimmed back to the week on approval-date."""

    HEADER = ["approval-date", "reimbursement-id", "sku", "amazon-order-id",
              "amount-total", "quantity-reimbursed-total"]

    def test_fatal_retries_from_the_day_before_and_keeps_only_the_week(self) -> None:
        calls = []

        def fake(host, rt, ws, we):
            calls.append((ws, we))
            if ws == "2026-03-02":
                raise fees.ReportFatal("GET_FBA_REIMBURSEMENTS_DATA failed: FATAL")
            return _tsv(self.HEADER,
                        ["2026-03-01T21:00:00+00:00", "R-SUN", "SKU-1001", "O-1", "5", "1"],
                        ["2026-03-02T08:00:00+00:00", "R-MON", "SKU-1001", "O-1", "5", "1"],
                        ["2026-03-08T23:59:00+00:00", "R-END", "SKU-1001", "O-1", "5", "1"])

        with patch.object(fees, "_create_and_download", side_effect=fake):
            total, errors = fees.sync(self.conn, date(2026, 3, 2), ["reimbursements"])
        self.assertEqual(errors, [])
        self.assertEqual(calls, [("2026-03-02", "2026-03-08"), ("2026-03-01", "2026-03-08")])
        got = self.conn.execute("SELECT reimbursement_id FROM amazon_fba_reimbursements "
                                "ORDER BY 1").fetchall()
        self.assertEqual(got, [("R-END",), ("R-MON",)])

    def test_second_fatal_is_recorded_failed_for_the_heal(self) -> None:
        with patch.object(fees, "_create_and_download",
                          side_effect=fees.ReportFatal("FATAL")):
            total, errors = fees.sync(self.conn, date(2026, 3, 2), ["reimbursements"])
        self.assertEqual(len(errors), 1)
        self.assertEqual(self._cov("reimbursements", "2026-03-02")[0], "failed")

    def test_shipments_fatal_is_not_widened(self) -> None:
        calls = []

        def fake(host, rt, ws, we):
            calls.append(ws)
            raise fees.ReportFatal("FATAL")

        with patch.object(fees, "_create_and_download", side_effect=fake):
            fees.sync(self.conn, date(2026, 3, 2), ["shipments"])
        self.assertEqual(calls, ["2026-03-02"])


class KeepWindowTests(unittest.TestCase):
    def test_rows_outside_the_week_are_dropped_and_blank_dates_kept(self) -> None:
        text = _tsv(["reimbursement-id", "approval-date"],
                    ["a", "2026-03-01T23:59:59+00:00"], ["b", "2026-03-02T00:00:00+00:00"],
                    ["c", "2026-03-08T23:59:59+00:00"], ["d", "2026-03-09T00:00:00+00:00"],
                    ["e", ""])
        kept = [r["reimbursement-id"] for r in
                fees._rows(fees._keep_window(text, "approval-date", "2026-03-02", "2026-03-08"))]
        self.assertEqual(kept, ["b", "c", "e"])

    def test_missing_date_column_raises_rather_than_storing_the_wide_window(self) -> None:
        with self.assertRaises(RuntimeError):
            fees._keep_window(_tsv(["x"], ["1"]), "approval-date", "2026-03-02", "2026-03-08")


class CoverageMigrationTests(unittest.TestCase):
    def test_old_table_gains_report_id_and_record_coverage_still_writes(self) -> None:
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE amazon_fees_coverage (report TEXT NOT NULL, "
                     "week_start TEXT NOT NULL, week_end TEXT NOT NULL, status TEXT NOT NULL, "
                     "rows_written INTEGER NOT NULL DEFAULT 0, attempts INTEGER NOT NULL "
                     "DEFAULT 0, last_error TEXT, last_attempt_at TEXT NOT NULL, "
                     "PRIMARY KEY (report, week_start))")
        fees.ensure_schema(conn)
        fees.ensure_schema(conn)  # idempotent
        fees.record_coverage(conn, "shipments", "2026-03-02", "2026-03-08", "pending",
                             0, "queued", "t", report_id="RPT-9")
        self.assertEqual(fees.pending_weeks(conn, "shipments", date(2026, 3, 9)),
                         [(date(2026, 3, 2), "RPT-9")])


if __name__ == "__main__":
    unittest.main()
