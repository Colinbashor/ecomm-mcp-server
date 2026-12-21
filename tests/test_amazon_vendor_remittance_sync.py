"""Hermetic tests for amazon_vendor_remittance_sync.py: no network, in-memory SQLite.

Pins: line categorisation from Amazon's free text (co-op / damage allowance /
SPA agreement ids, shortage and price claims with the claimed invoice,
advertising, return freight, receivable provisions, inventory invoices with
PO and FC); header and line shaping (breakdowns, related identifiers);
per-payment reconciliation, including a $0 netting payment; settled payments
not re-fetched while IN_PROGRESS ones are; --refetch-lines; nextToken and
nextTokenForLineItems paging with a runaway guard; <=90-day windows and the
1-year floor clamp; coverage rows; `degraded` on an empty or unreconciled
run; column migration; dry run making no calls.
"""
from __future__ import annotations

import sqlite3
import unittest
from datetime import date
from unittest import mock

import amazon_vendor_remittance_sync as rem
from warehouse import amazon_vendor as av

ENV = {"SPAPI_CLIENT_ID": "cid", "SPAPI_CLIENT_SECRET": "cs",
       "SPAPI_VENDOR_REFRESH_TOKEN": "vendor-rt", "SPAPI_MARKETPLACE_ID": "ATVPDKIKX0DER"}


def _c(x):
    return {"currencyAmount": x, "currencyCode": "USD"}


def header(pid, amount, status="SUCCESSFUL", lines=2, day="2026-11-25"):
    return {"uniquePaymentId": pid, "paymentNumber": f"N{pid}", "paymentDate": f"{day}T00:00:00Z",
            "paymentAmount": _c(amount), "paymentAmountInInvoiceCurrency": _c(amount),
            "exchangeRate": 1, "paymentMethod": "EFT", "remittanceStatus": status,
            "lineItemCount": lines, "countryCode": "US",
            "relatedIdentifiers": [
                {"relatedIdentifierName": "VENDOR_CODE", "relatedIdentifierValue": ["VENDOR1"]},
                {"relatedIdentifierName": "PAYEE_CODE", "relatedIdentifierValue": ["VENDOR1"]}]}


def item(inv, itype, desc, total, paid, discount=0.0, net=None):
    return {"invoiceNumber": inv, "invoiceIssueDate": "2026-10-22T00:00:00Z",
            "invoiceType": itype, "description": desc,
            "totalAmount": _c(total),
            "totalAmountBreakdown": [{"breakdownType": "InvoiceAmount", "breakdownAmount": _c(total)},
                                     {"breakdownType": "TaxAmount", "breakdownAmount": _c(0)}],
            "withholdingAmount": _c(0),
            "netAmountPaid": _c(net if net is not None else round(paid + discount, 2)),
            "netAmountPaidBreakdown": [
                {"breakdownType": "AmountPaid", "breakdownAmount": _c(paid)},
                {"breakdownType": "TermsDiscountTaken", "breakdownAmount": _c(discount)}],
            "paymentTerms": "10075",
            "relatedItemIdentifiers": [{"relatedIdentifierName": "VENDOR_CODE",
                                        "relatedIdentifierValue": ["VENDOR1"]}]}


INVOICE = item("SI1001", "Inventory", "1TESTPO1/ABC1/", 1000.0, 980.0, 20.0)
COOP = item("6430-1234567890", "Contra Cogs", "Co-op-12345678-6430-1234567890",
            -500.0, -300.0, net=-300.0)


def mem():
    conn = sqlite3.connect(":memory:")
    rem.ensure_schema(conn)
    return conn


class FakeAPI:
    """Serves headers per window and lines per payment; records every call."""

    def __init__(self, headers, lines, header_pages=1, line_pages=1):
        self.headers, self.lines = headers, lines
        self.header_pages, self.line_pages = header_pages, line_pages
        self.calls: list[tuple[str, dict]] = []

    def __call__(self, path, params):
        self.calls.append((path, dict(params or {})))
        if path == rem.BASE:
            page = int((params.get("nextToken") or "p0")[1:])
            body = {"remittances": self.headers if page == 0 else [],
                    "numOfRecords": len(self.headers)}
            if page + 1 < self.header_pages:
                body["nextToken"] = f"p{page + 1}"
            return body
        pid = path.rsplit("/", 1)[1]
        items = self.lines[pid]
        page = int((params.get("nextTokenForLineItems") or "q0")[1:])
        per = -(-len(items) // self.line_pages)
        body = {"remittanceItems": items[page * per:(page + 1) * per]}
        if page + 1 < self.line_pages:
            body["nextTokenForLineItems"] = f"q{page + 1}"
        return body

    def line_calls(self):
        return [p for p, _ in self.calls if p != rem.BASE]


class CategorizeTests(unittest.TestCase):
    def cat(self, itype, inv, desc, amount=-1.0):
        return rem.categorize(itype, inv, desc, amount)

    def test_contra_cogs_agreements(self):
        c = self.cat("Contra Cogs", "6430-1", "Co-op-12345678-6430-1234567890")
        self.assertEqual((c["category"], c["agreement_kind"], c["agreement_id"]),
                         ("coop", "Co-op", "12345678"))
        c = self.cat("Contra Cogs", "6430-2", "Damage Allowance-23456789-6430-2345678901")
        self.assertEqual((c["category"], c["agreement_id"]), ("damage_allowance", "23456789"))
        c = self.cat("Contra Cogs", "6430-3", "SPA-34567890-6430-3456789012")
        self.assertEqual((c["category"], c["agreement_kind"]), ("spa", "SPA"))
        c = self.cat("Contra Cogs", "6430-4", "something new")
        self.assertEqual((c["category"], c["agreement_id"]), ("contra_cogs_other", None))

    def test_older_agreement_format(self):
        c = self.cat("Contra Cogs", "INV-OLD-1", "513 - Coop Advertising: Agreement ID 45678901")
        self.assertEqual((c["category"], c["agreement_kind"], c["agreement_id"]),
                         ("coop", "Coop Advertising", "45678901"))
        c = self.cat("Contra Cogs", "INV-OLD-2", "51702 - SnS Allowance: Agreement ID 56789012")
        self.assertEqual((c["category"], c["agreement_id"]), ("sns_allowance", "56789012"))

    def test_chargebacks_and_vendor_returns(self):
        c = self.cat("Chargebacks", "1000000001VCBSINVR", "Receiving Accuracy, POs: 1, Issues total: 2")
        self.assertEqual((c["category"], c["chargeback_type"]), ("chargeback", "Receiving Accuracy"))
        self.assertEqual(self.cat("Distributor returns", "9000001", "AUG-26-RETURNS")["category"],
                         "vendor_return")

    def test_claims_carry_the_claimed_invoice(self):
        c = self.cat("Inventory", "SI100001SC", "Shortage Claim for Invoice - SI100001")
        self.assertEqual((c["category"], c["claim_invoice_number"]), ("shortage_claim", "SI100001"))
        c = self.cat("Inventory", "SI100002PC", "Price Claim for Invoice - SI100002")
        self.assertEqual((c["category"], c["claim_invoice_number"]), ("price_claim", "SI100002"))

    def test_other_kinds(self):
        self.assertEqual(self.cat("Amazon Marketing Services", "100XYZ26",
                                  "DFP for AR Invoice: 100XYZ26")["category"], "advertising")
        self.assertEqual(self.cat("Others", "9000_RETFREIGHT_6430",
                                  "RETURN FREIGHT CHARGES_Aug-26")["category"], "return_freight")
        self.assertEqual(self.cat("Others", "260101_PROVISION_FOR_RECEIVABLE-R",
                                  "REVERSAL FOR 260101_PROVISION_FOR_RECEIVABLE", 5.0)["category"],
                         "receivable_provision")
        self.assertEqual(self.cat("Mystery", "X1", "??")["category"], "other")

    def test_inventory_invoice_po_and_fc(self):
        c = self.cat("Inventory", "SI100003", "1TESTPO1/ABC1/", 1234.56)
        self.assertEqual((c["category"], c["purchase_order_number"], c["fulfillment_center"]),
                         ("inventory_invoice", "1TESTPO1", "ABC1"))
        # a negative Inventory line that is not a recognised claim stays visible
        self.assertEqual(self.cat("Inventory", "SI1X", "odd", -3.0)["category"], "inventory_other")


class ShapeTests(unittest.TestCase):
    def test_header_row(self):
        r = rem.header_row(header("P1", 680.0), "now")
        self.assertEqual((r["unique_payment_id"], r["payment_amount"], r["payment_currency"],
                          r["vendor_codes"], r["payee_codes"], r["line_item_count"]),
                         ("P1", 680.0, "USD", "VENDOR1", "VENDOR1", 2))

    def test_line_rows_breakdowns(self):
        rows = rem.line_rows("P1", [INVOICE, COOP], "now")
        self.assertEqual([r["line_no"] for r in rows], [1, 2])
        inv = rows[0]
        self.assertEqual((inv["total_amount"], inv["invoice_amount"], inv["tax_amount"],
                          inv["net_amount_paid"], inv["amount_paid"], inv["terms_discount_taken"],
                          inv["purchase_order_number"]),
                         (1000.0, 1000.0, 0.0, 1000.0, 980.0, 20.0, "1TESTPO1"))
        coop = rows[1]
        # partially applied: face value -500, only -300 moved in this payment
        self.assertEqual((coop["total_amount"], coop["net_amount_paid"], coop["agreement_id"]),
                         (-500.0, -300.0, "12345678"))
        self.assertEqual(rem.lines_paid(rows), 680.0)


class RunTests(unittest.TestCase):
    def setUp(self):
        self.env = mock.patch.dict("os.environ", ENV)
        self.env.start()
        self.addCleanup(self.env.stop)

    def run_once(self, conn, api, refetch=False, start=date(2026, 11, 1), end=date(2026, 11, 30)):
        return rem.run(conn, start, end, "stamp", refetch_lines=refetch, get=api)

    def test_reconciled_payment_is_stored_and_settled(self):
        conn = mem()
        api = FakeAPI([header("P1", 680.0)], {"P1": [INVOICE, COOP]})
        res = self.run_once(conn, api)
        self.assertEqual(rem.run_status(res), "ok")
        row = conn.execute("SELECT lines_stored, lines_amount_paid, reconciled, lines_complete "
                           "FROM amazon_vendor_remittance").fetchone()
        self.assertEqual(row, (2, 680.0, 1, 1))
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM amazon_vendor_remittance_lines")
                         .fetchone()[0], 2)

    def test_zero_netting_payment_reconciles(self):
        conn = mem()
        hold = item("X_PROVISION_FOR_RECEIVABLE", "Others", "hold", -980.0, -980.0)
        api = FakeAPI([header("P0", 0.0)], {"P0": [INVOICE, hold]})
        res = self.run_once(conn, api)
        self.assertEqual(rem.run_status(res), "ok")
        self.assertEqual(conn.execute("SELECT reconciled FROM amazon_vendor_remittance")
                         .fetchone()[0], 1)

    def test_unreconciled_payment_degrades_and_is_refetched(self):
        conn = mem()
        api = FakeAPI([header("P1", 999.0)], {"P1": [INVOICE, COOP]})
        res = self.run_once(conn, api)
        self.assertEqual((rem.run_status(res), res["unreconciled"]), ("degraded", ["P1"]))
        self.assertEqual(conn.execute("SELECT reconciled, lines_complete "
                                      "FROM amazon_vendor_remittance").fetchone(), (0, 0))
        self.run_once(conn, api)
        self.assertEqual(len(api.line_calls()), 2)

    def test_settled_skipped_in_progress_refetched(self):
        conn = mem()
        api = FakeAPI([header("P1", 680.0), header("P2", 0.0, status="IN_PROGRESS", lines=0)],
                      {"P1": [INVOICE, COOP], "P2": []})
        self.run_once(conn, api)
        api.calls.clear()
        res = self.run_once(conn, api)
        self.assertEqual(api.line_calls(), [f"{rem.BASE}/P2"])
        self.assertEqual(res["in_progress"], 1)
        # the skipped payment keeps its stored lines and reconciliation
        self.assertEqual(conn.execute(
            "SELECT lines_stored, lines_complete FROM amazon_vendor_remittance "
            "WHERE unique_payment_id='P1'").fetchone(), (2, 1))
        api.calls.clear()
        self.run_once(conn, api, refetch=True)
        self.assertEqual(len(api.line_calls()), 2)

    def test_lines_replaced_wholesale(self):
        conn = mem()
        self.run_once(conn, FakeAPI([header("P1", 680.0, status="IN_PROGRESS")],
                                    {"P1": [INVOICE, COOP]}))
        self.run_once(conn, FakeAPI([header("P1", 1000.0, lines=1)], {"P1": [INVOICE]}),
                      refetch=True)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM amazon_vendor_remittance_lines")
                         .fetchone()[0], 1)

    def test_first_seen_survives(self):
        conn = mem()
        api = FakeAPI([header("P1", 680.0)], {"P1": [INVOICE, COOP]})
        rem.run(conn, date(2026, 11, 1), date(2026, 11, 30), "first", get=api)
        rem.run(conn, date(2026, 11, 1), date(2026, 11, 30), "second", get=api)
        self.assertEqual(conn.execute("SELECT first_seen_at, synced_at FROM amazon_vendor_remittance")
                         .fetchone(), ("first", "second"))

    def test_paging_both_levels(self):
        conn = mem()
        api = FakeAPI([header("P1", 680.0)], {"P1": [INVOICE, COOP]},
                      header_pages=3, line_pages=2)
        res = self.run_once(conn, api)
        self.assertEqual(res["lines"], 2)
        self.assertEqual(sum(1 for p, _ in api.calls if p == rem.BASE), 3)
        self.assertEqual(api.calls[1][1]["nextToken"], "p1")
        self.assertEqual(api.line_calls(), [f"{rem.BASE}/P1"] * 2)

    def test_runaway_guard(self):
        with mock.patch.object(rem, "MAX_PAGES", 3):
            api = FakeAPI([], {}, header_pages=10)
            with self.assertRaises(RuntimeError):
                rem.fetch_headers("a", "b", api)

    def test_empty_window_degrades_and_records_coverage(self):
        conn = mem()
        res = self.run_once(conn, FakeAPI([], {}))
        self.assertEqual(rem.run_status(res), "degraded")
        self.assertEqual(conn.execute("SELECT payments_returned, num_of_records, pages "
                                      "FROM amazon_vendor_remittance_coverage").fetchone(),
                         (0, 0, 1))

    def test_windows_respect_90_days(self):
        w = rem.windows(date(2025, 12, 2), date(2026, 12, 1))
        self.assertEqual(w[0], (date(2025, 12, 2), date(2026, 3, 1)))
        self.assertTrue(all((e - s).days + 1 <= rem.MAX_WINDOW_DAYS for s, e in w))
        self.assertEqual(w[-1][1], date(2026, 12, 1))
        for (s1, e1), (s2, _) in zip(w, w[1:]):
            self.assertEqual((s2 - e1).days, 1)  # contiguous, no gap, no overlap

    def test_window_params_cover_whole_days(self):
        conn = mem()
        api = FakeAPI([], {})
        self.run_once(conn, api, start=date(2026, 11, 1), end=date(2026, 11, 30))
        q = api.calls[0][1]
        self.assertEqual((q["startDate"], q["endDate"], q["marketplaceId"]),
                         ("2026-11-01T00:00:00Z", "2026-11-30T23:59:59Z", "ATVPDKIKX0DER"))

    def test_migration_adds_missing_column(self):
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE amazon_vendor_remittance_lines (unique_payment_id TEXT, "
                     "line_no INTEGER, synced_at TEXT)")
        rem.ensure_schema(conn)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(amazon_vendor_remittance_lines)")}
        self.assertIn("agreement_id", cols)


class MainTests(unittest.TestCase):
    def test_dry_run_makes_no_remittance_calls(self):
        with mock.patch.dict("os.environ", ENV), \
                mock.patch.object(av, "access_token", return_value="t") as tok, \
                mock.patch.object(av, "get_json") as get, \
                mock.patch.object(rem.warehouse_db, "connect") as connect:
            self.assertEqual(rem.main(["--dry-run", "--start", "2000-01-01"]), 0)
        tok.assert_called_once()
        get.assert_not_called()
        connect.assert_not_called()

    def test_missing_env_skips(self):
        with mock.patch.dict("os.environ", {}, clear=True), \
                mock.patch.object(av, "get_json") as get:
            self.assertEqual(rem.main([]), 1)
        get.assert_not_called()


if __name__ == "__main__":
    unittest.main()
