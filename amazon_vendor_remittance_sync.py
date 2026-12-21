r"""
Amazon Vendor Central payments -> warehouse (Finance Remittance API, READ-ONLY).

What Amazon actually paid the vendor, and every line netted into each payment: the
PO invoices it paid (less the terms discount), and every deduction taken from
them -- co-op, damage allowance and SPA ("Contra Cogs"), shortage and price
claims, advertising invoices, return freight, receivable provisions. This is
the same data as Vendor Central > Payments > Remittance.

Endpoints (Finance Remittance API 2026-03-17, vendor token):
  GET /finances/remittances/2026-03-17/remittances                  payment headers by payment date, nextToken pages
  GET /finances/remittances/2026-03-17/remittances/{uniquePaymentId} one payment's line items, nextTokenForLineItems pages

Tables:
  amazon_vendor_remittance           one row per payment (header + reconciliation of its lines)
  amazon_vendor_remittance_lines     one row per line netted into a payment, with a derived category
  amazon_vendor_remittance_coverage  every payment-date window asked for and what came back

!! ONE YEAR OF HISTORY, THEN IT IS GONE. startDate may be no earlier than a
!! year ago and one request spans at most 90 days (API model 2026-03-17).
!! Rows here are the only copy past that: never delete them (AGENTS.md data
!! rule 3), and backfill the full year on first install (--start).

Verified live 2026-12-01 (US):
  * A payment's lines reconcile exactly: SUM(lines.amount_paid) = header
    payment amount, including $0.00 "netting" payments where deductions
    cancel invoices. The script checks this per payment (`reconciled`).
  * A deduction can be applied over several payments: one payment may apply
    only a small part of a large co-op invoice. Sum
    `net_amount_paid` (what moved in THIS payment), never `total_amount`
    (the invoice's face value) across payments.
  * Co-op lines carry the agreement number in the description,
    "Co-op-12345678-6430-1234567890" -> agreement 12345678; parsed into
    `agreement_kind` / `agreement_id`. The agreement TERMS (accrual %, basis)
    are not in any API -- Vendor Central > Payments > Co-op only.

Resume: a payment whose status is SUCCESSFUL and whose stored lines are
complete and reconciled (`lines_complete = 1`) is not fetched again; an
IN_PROGRESS one is re-fetched every run until it settles.

USAGE:
  python amazon_vendor_remittance_sync.py                     # payments dated in the last 30 days
  python amazon_vendor_remittance_sync.py --dry-run           # windows + token check; no calls past that, no writes
  python amazon_vendor_remittance_sync.py --start 2025-12-02  # backfill (clamped to the 1-year floor), 90-day windows
  python amazon_vendor_remittance_sync.py --refetch-lines     # re-pull lines even for settled payments
"""
from __future__ import annotations

import argparse
import re
import sqlite3
import sys
from datetime import date, datetime, timedelta, timezone

from dotenv import load_dotenv

from warehouse import amazon_vendor as av
from warehouse import db as warehouse_db

load_dotenv()

PLATFORM = "amazon_vendor_remittance"
BASE = "/finances/remittances/2026-03-17/remittances"
DEFAULT_DAYS = 30
MAX_WINDOW_DAYS = 90    # the API's maximum startDate..endDate span
FLOOR_DAYS = 364        # "minimum start date is one year ago"; a day of slack
MAX_PAGES = 500         # runaway guard: a nextToken that never ends is a bug, not data
RECON_TOLERANCE = 0.01  # dollars

DDL = """
CREATE TABLE IF NOT EXISTS amazon_vendor_remittance (
    unique_payment_id       TEXT PRIMARY KEY,
    payment_number          TEXT,      -- the reference shown in Vendor Central / on the bank side
    payment_date            TEXT,      -- UTC ISO timestamp (midnight)
    payment_amount          REAL,      -- what was transferred; 0 for a pure netting run
    payment_currency        TEXT,
    payment_amount_invoice_ccy REAL,
    invoice_currency        TEXT,
    exchange_rate           REAL,
    payment_method          TEXT,      -- EFT
    remittance_status       TEXT,      -- IN_PROGRESS | SUCCESSFUL | FAILED
    line_item_count         INTEGER,   -- as the header states
    lines_stored            INTEGER,   -- lines actually fetched and stored
    lines_amount_paid       REAL,      -- SUM(lines.amount_paid)
    reconciled              INTEGER,   -- 1 when lines_amount_paid = payment_amount (to the cent)
    lines_complete          INTEGER,   -- 1 = SUCCESSFUL, all lines stored, reconciled: never re-fetched
    vendor_codes            TEXT,      -- comma list from relatedIdentifiers VENDOR_CODE
    payee_codes             TEXT,
    country_code            TEXT,
    first_seen_at           TEXT NOT NULL,
    synced_at               TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS amazon_vendor_remittance_lines (
    unique_payment_id       TEXT NOT NULL,
    line_no                 INTEGER NOT NULL,  -- position in the API's list (no line id exists)
    invoice_number          TEXT,
    invoice_issue_date      TEXT,
    invoice_type            TEXT,      -- Amazon's: Inventory | Contra Cogs | Amazon Marketing Services | Others
    category                TEXT,      -- derived, see categorize()
    description             TEXT,
    agreement_kind          TEXT,      -- Contra Cogs only: Co-op | Damage Allowance | SPA | Coop Advertising | SnS Allowance ...
    agreement_id            TEXT,      -- Contra Cogs only: the agreement number in the description
    chargeback_type         TEXT,      -- Chargebacks only: Receiving Accuracy | In Full Delivery ...
    claim_invoice_number    TEXT,      -- shortage / price claims: the vendor invoice claimed against
    purchase_order_number   TEXT,      -- inventory invoices: PO from "PO/FC/" in the description
    fulfillment_center      TEXT,      -- inventory invoices: FC code from the same
    total_amount            REAL,      -- invoice face value (signed; deductions negative)
    invoice_amount          REAL,      -- totalAmountBreakdown InvoiceAmount
    tax_amount              REAL,      -- totalAmountBreakdown TaxAmount
    withholding_amount      REAL,
    net_amount_paid         REAL,      -- applied in THIS payment, before splitting out the discount
    amount_paid             REAL,      -- netAmountPaidBreakdown AmountPaid: sums to the payment
    terms_discount_taken    REAL,      -- netAmountPaidBreakdown TermsDiscountTaken
    currency                TEXT,
    payment_terms           TEXT,      -- Amazon's terms code, e.g. 10075
    vendor_codes            TEXT,
    synced_at               TEXT NOT NULL,
    PRIMARY KEY (unique_payment_id, line_no)
);
CREATE TABLE IF NOT EXISTS amazon_vendor_remittance_coverage (
    window_start      TEXT NOT NULL,
    window_end        TEXT NOT NULL,
    payments_returned INTEGER NOT NULL,
    num_of_records    INTEGER,          -- the API's own total for the window
    pages             INTEGER NOT NULL,
    synced_at         TEXT NOT NULL,
    PRIMARY KEY (window_start, window_end)
);
"""


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Create the tables, then add any column a table created by an older
    version of this script lacks (ALTER appends, so INSERTs name columns)."""
    conn.executescript(DDL)
    # Strip comments before splitting on ";": a semicolon inside a column
    # comment would otherwise cut the statement and silently stop migrating
    # every column after it.
    bare = "\n".join(line.split("--", 1)[0] for line in DDL.splitlines())
    for stmt in bare.split(";"):
        if "CREATE TABLE" not in stmt:
            continue
        table = stmt.split("EXISTS", 1)[1].split("(", 1)[0].strip()
        have = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        body = stmt.split("(", 1)[1]
        for line in body.splitlines():
            line = line.split("--", 1)[0].strip().rstrip(",")
            if not line or line.upper().startswith("PRIMARY KEY") or line == ")":
                continue
            name, decl = line.split(None, 1)
            if name not in have:
                decl = decl.replace("PRIMARY KEY", "").replace("NOT NULL", "").strip()
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
    conn.commit()


# ---- pure shaping -----------------------------------------------------------

def _amt(c) -> tuple[float | None, str | None]:
    if not isinstance(c, dict) or c.get("currencyAmount") is None:
        return None, None
    return float(c["currencyAmount"]), c.get("currencyCode")


def _breakdown(items, kind: str) -> float | None:
    for b in items or []:
        if b.get("breakdownType") == kind:
            return _amt(b.get("breakdownAmount"))[0]
    return None


def _ids(items, name: str) -> str | None:
    for x in items or []:
        if x.get("relatedIdentifierName") == name:
            vals = [str(v) for v in x.get("relatedIdentifierValue") or []]
            return ",".join(vals) or None
    return None


# Two Contra Cogs description formats, both seen 2026-12-01, carrying the same
# agreement ids (one agreement id appeared in both):
#   current: "Co-op-12345678-6430-1234567890", "Damage Allowance-23456789-6430-2345678901",
#            "SPA-34567890-6430-3456789012"  = <kind>-<agreement>-<invoice number>
#   older:   "513 - Coop Advertising: Agreement ID 45678901",
#            "51702 - SnS Allowance: Agreement ID 56789012"
_AGREEMENT = re.compile(r"^(?P<kind>.+?)-(?P<agreement>\d+)-(?P<invoice>[\d-]+)$")
_AGREEMENT_OLD = re.compile(r"^\d+\s*-\s*(?P<kind>.+?):\s*Agreement ID\s*(?P<agreement>\d+)", re.I)
_AGREEMENT_CATEGORY = {"co-op": "coop", "coop advertising": "coop",
                       "damage allowance": "damage_allowance", "spa": "spa",
                       "sns allowance": "sns_allowance"}
# "Shortage Claim for Invoice - SI100001"
_CLAIM = re.compile(r"^(?P<kind>Shortage|Price) Claim for Invoice - (?P<invoice>\S+)", re.I)
# inventory invoice description "1TESTPO1/ABC1/" = PO / fulfilment centre
_PO_FC = re.compile(r"^(?P<po>[A-Z0-9]{8})/(?P<fc>[A-Z0-9]{3,5})/?$")


def categorize(invoice_type: str | None, invoice_number: str | None,
               description: str | None, amount: float | None) -> dict:
    """Derive a category plus the identifiers embedded in Amazon's text.

    The category is OURS, built from Amazon's free-text `description` and
    invoice-number conventions as seen on 2026-12-01; `invoice_type` and
    `description` are kept verbatim so a rule can be revised later. A line
    no rule recognises is `other`, never dropped."""
    it = (invoice_type or "").strip()
    inv = invoice_number or ""
    desc = (description or "").strip()
    out = {"category": "other", "agreement_kind": None, "agreement_id": None,
           "chargeback_type": None, "claim_invoice_number": None,
           "purchase_order_number": None, "fulfillment_center": None}
    if it.lower() == "contra cogs":
        m = _AGREEMENT.match(desc) or _AGREEMENT_OLD.match(desc)
        kind = m.group("kind").strip() if m else None
        out.update(agreement_kind=kind, agreement_id=m.group("agreement") if m else None)
        out["category"] = _AGREEMENT_CATEGORY.get((kind or "").lower(), "contra_cogs_other")
        return out
    if it.lower() == "amazon marketing services":
        out["category"] = "advertising"
        return out
    if it.lower() == "chargebacks":
        # "Receiving Accuracy, POs: 1, Issues total: 2"
        out["category"] = "chargeback"
        out["chargeback_type"] = desc.split(",", 1)[0].strip() or None
        return out
    if it.lower() == "distributor returns":
        out["category"] = "vendor_return"
        return out
    m = _CLAIM.match(desc)
    if m:
        out["category"] = f"{m.group('kind').lower()}_claim"
        out["claim_invoice_number"] = m.group("invoice")
        return out
    if "RETFREIGHT" in inv.upper():
        out["category"] = "return_freight"
        return out
    if "PROVISION_FOR" in inv.upper():
        out["category"] = "receivable_provision"
        return out
    if it.lower() == "inventory":
        m = _PO_FC.match(desc)
        if m:
            out.update(purchase_order_number=m.group("po"), fulfillment_center=m.group("fc"))
        out["category"] = "inventory_invoice" if (amount or 0) >= 0 else "inventory_other"
        return out
    return out


def header_row(h: dict, stamp: str) -> dict:
    pay, pay_ccy = _amt(h.get("paymentAmount"))
    inv_amt, inv_ccy = _amt(h.get("paymentAmountInInvoiceCurrency"))
    rel = h.get("relatedIdentifiers")
    return {
        "unique_payment_id": str(h["uniquePaymentId"]),
        "payment_number": h.get("paymentNumber"),
        "payment_date": h.get("paymentDate"),
        "payment_amount": pay, "payment_currency": pay_ccy,
        "payment_amount_invoice_ccy": inv_amt, "invoice_currency": inv_ccy,
        "exchange_rate": None if h.get("exchangeRate") is None else float(h["exchangeRate"]),
        "payment_method": h.get("paymentMethod"),
        "remittance_status": h.get("remittanceStatus"),
        "line_item_count": h.get("lineItemCount"),
        "vendor_codes": _ids(rel, "VENDOR_CODE"),
        "payee_codes": _ids(rel, "PAYEE_CODE"),
        "country_code": h.get("countryCode"),
        "synced_at": stamp,
    }


def line_rows(payment_id: str, items: list[dict], stamp: str) -> list[dict]:
    rows = []
    for i, it in enumerate(items, start=1):
        total, ccy = _amt(it.get("totalAmount"))
        net, ccy2 = _amt(it.get("netAmountPaid"))
        row = {
            "unique_payment_id": payment_id, "line_no": i,
            "invoice_number": it.get("invoiceNumber"),
            "invoice_issue_date": it.get("invoiceIssueDate"),
            "invoice_type": it.get("invoiceType"),
            "description": it.get("description"),
            "total_amount": total,
            "invoice_amount": _breakdown(it.get("totalAmountBreakdown"), "InvoiceAmount"),
            "tax_amount": _breakdown(it.get("totalAmountBreakdown"), "TaxAmount"),
            "withholding_amount": _amt(it.get("withholdingAmount"))[0],
            "net_amount_paid": net,
            "amount_paid": _breakdown(it.get("netAmountPaidBreakdown"), "AmountPaid"),
            "terms_discount_taken": _breakdown(it.get("netAmountPaidBreakdown"),
                                               "TermsDiscountTaken"),
            "currency": ccy or ccy2,
            "payment_terms": it.get("paymentTerms"),
            "vendor_codes": _ids(it.get("relatedItemIdentifiers"), "VENDOR_CODE"),
            "synced_at": stamp,
        }
        row.update(categorize(row["invoice_type"], row["invoice_number"],
                              row["description"], total))
        rows.append(row)
    return rows


def lines_paid(rows: list[dict]) -> float:
    """What the lines say was paid. `amount_paid` is the breakdown that sums
    to the payment; fall back to net_amount_paid when a line has no breakdown."""
    total = 0.0
    for r in rows:
        v = r["amount_paid"] if r["amount_paid"] is not None else r["net_amount_paid"]
        total += v or 0.0
    return round(total, 2)


# ---- writes ---------------------------------------------------------------------

def _upsert(conn: sqlite3.Connection, table: str, rows: list[dict]) -> None:
    if not rows:
        return
    cols = list(rows[0].keys())
    conn.executemany(
        f"INSERT OR REPLACE INTO {table} ({', '.join(cols)}) "
        f"VALUES ({', '.join('?' for _ in cols)})",
        [tuple(r[c] for c in cols) for r in rows])


def store_payment(conn: sqlite3.Connection, header: dict, lines: list[dict] | None) -> None:
    """Upsert a header. With `lines`, replace that payment's lines wholesale
    and record the reconciliation; without, keep whatever lines are stored
    (a settled payment we chose not to re-fetch)."""
    prior = conn.execute(
        "SELECT first_seen_at, lines_stored, lines_amount_paid, reconciled, lines_complete "
        "FROM amazon_vendor_remittance WHERE unique_payment_id=?",
        (header["unique_payment_id"],)).fetchone()
    row = dict(header)
    row["first_seen_at"] = prior[0] if prior else header["synced_at"]
    if lines is None:
        row.update(lines_stored=prior[1] if prior else None,
                   lines_amount_paid=prior[2] if prior else None,
                   reconciled=prior[3] if prior else None,
                   lines_complete=prior[4] if prior else 0)
    else:
        paid = lines_paid(lines)
        ok = (header["payment_amount"] is not None
              and abs(paid - header["payment_amount"]) <= RECON_TOLERANCE)
        complete = (header["remittance_status"] == "SUCCESSFUL" and ok
                    and (header["line_item_count"] is None
                         or len(lines) == header["line_item_count"]))
        row.update(lines_stored=len(lines), lines_amount_paid=paid,
                   reconciled=int(ok), lines_complete=int(complete))
    with conn:
        _upsert(conn, "amazon_vendor_remittance", [row])
        if lines is not None:
            conn.execute("DELETE FROM amazon_vendor_remittance_lines WHERE unique_payment_id=?",
                         (header["unique_payment_id"],))
            _upsert(conn, "amazon_vendor_remittance_lines", lines)


def record_coverage(conn: sqlite3.Connection, start: str, end: str, returned: int,
                    num_of_records, pages: int, stamp: str) -> None:
    with conn:
        conn.execute(
            """INSERT OR REPLACE INTO amazon_vendor_remittance_coverage
               (window_start, window_end, payments_returned, num_of_records, pages, synced_at)
               VALUES (?,?,?,?,?,?)""", (start, end, returned, num_of_records, pages, stamp))


def settled_ids(conn: sqlite3.Connection) -> set[str]:
    return {r[0] for r in conn.execute(
        "SELECT unique_payment_id FROM amazon_vendor_remittance WHERE lines_complete = 1")}


# ---- API ------------------------------------------------------------------------

def fetch_headers(start: str, end: str, get=None) -> tuple[list[dict], int, int | None]:
    """All payment headers dated in [start, end]. Raises past MAX_PAGES rather
    than storing a truncated set (AGENTS.md engineering rule 7)."""
    get = get or av.get_json
    out: list[dict] = []
    token = None
    total = None
    for page in range(1, MAX_PAGES + 1):
        q = {"marketplaceId": av.marketplace_id(), "startDate": start, "endDate": end}
        if token:
            q["nextToken"] = token
        body = get(BASE, q) or {}
        out += body.get("remittances") or []
        total = body.get("numOfRecords", total)
        token = body.get("nextToken")
        if not token:
            return out, page, total
    raise RuntimeError(f"{BASE}: still paging after {MAX_PAGES} pages")


def fetch_lines(payment_id: str, get=None) -> list[dict]:
    get = get or av.get_json
    out: list[dict] = []
    token = None
    for _ in range(MAX_PAGES):
        q = {"marketplaceId": av.marketplace_id()}
        if token:
            q["nextTokenForLineItems"] = token
        body = get(f"{BASE}/{payment_id}", q) or {}
        out += body.get("remittanceItems") or []
        token = body.get("nextTokenForLineItems")
        if not token:
            return out
    raise RuntimeError(f"{BASE}/{payment_id}: still paging after {MAX_PAGES} pages")


def _iso(d: date, end_of_day: bool = False) -> str:
    return f"{d.isoformat()}T{'23:59:59' if end_of_day else '00:00:00'}Z"


def windows(start: date, end: date) -> list[tuple[date, date]]:
    """Inclusive day windows of at most MAX_WINDOW_DAYS, oldest first."""
    out = []
    s = start
    while s <= end:
        e = min(s + timedelta(days=MAX_WINDOW_DAYS - 1), end)
        out.append((s, e))
        s = e + timedelta(days=1)
    return out


def run(conn: sqlite3.Connection, start: date, end: date, stamp: str,
        refetch_lines: bool = False, get=None) -> dict:
    get = get or av.get_json
    out = {"payments": 0, "lines_fetched_for": 0, "lines": 0, "unreconciled": [],
           "in_progress": 0, "rows": 0}
    done = set() if refetch_lines else settled_ids(conn)
    for ws, we in windows(start, end):
        s, e = _iso(ws), _iso(we, end_of_day=True)
        headers, pages, total = fetch_headers(s, e, get)
        record_coverage(conn, s, e, len(headers), total, pages, stamp)
        print(f"    payments dated {ws}..{we}: {len(headers)} "
              f"(API total {total}), {pages} page(s)", flush=True)
        for h in headers:
            hr = header_row(h, stamp)
            pid = hr["unique_payment_id"]
            if hr["remittance_status"] != "SUCCESSFUL":
                out["in_progress"] += 1
            lines = None
            if pid not in done:
                lines = line_rows(pid, fetch_lines(pid, get), stamp)
                out["lines_fetched_for"] += 1
                out["lines"] += len(lines)
                out["rows"] += len(lines)
            store_payment(conn, hr, lines)
            out["payments"] += 1
            out["rows"] += 1
            if lines is not None:
                rec = conn.execute("SELECT reconciled FROM amazon_vendor_remittance "
                                   "WHERE unique_payment_id=?", (pid,)).fetchone()
                if not rec[0]:
                    out["unreconciled"].append(pid)
    return out


def run_status(result: dict) -> str:
    """ok when payments came back and every fetched payment reconciled.
    `degraded` for an empty window (a vendor is typically paid several times a week, so an
    empty answer is far likelier a broken pull) or any payment whose lines do
    not add up to it (stored, flagged reconciled=0, re-fetched next run)."""
    if not result["payments"] or result["unreconciled"]:
        return "degraded"
    return "ok"


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--days", type=int, default=DEFAULT_DAYS,
                   help=f"payment dates in the last N days (default {DEFAULT_DAYS}); ignored with --start")
    p.add_argument("--start", help="first payment date YYYY-MM-DD (clamped to the 1-year floor)")
    p.add_argument("--end", help="last payment date YYYY-MM-DD, inclusive (default today, UTC)")
    p.add_argument("--refetch-lines", action="store_true",
                   help="re-pull line items even for settled, reconciled payments")
    p.add_argument("--dry-run", action="store_true",
                   help="print the windows and check the vendor token; no remittance calls, no writes")
    args = p.parse_args(argv)

    today = datetime.now(timezone.utc).date()
    end = date.fromisoformat(args.end) if args.end else today
    start = date.fromisoformat(args.start) if args.start else end - timedelta(days=args.days - 1)
    floor = today - timedelta(days=FLOOR_DAYS)
    if start < floor:
        print(f"  start {start} is past the API's 1-year floor; clamped to {floor}", flush=True)
        start = floor
    if start > end:
        p.error(f"empty window {start}..{end}")

    missing = av.missing_env()
    if missing:
        print(f"amazon_vendor_remittance_sync: missing env var(s) {', '.join(missing)}; "
              "skipping. See docs/amazon-vendor.md#setup.", file=sys.stderr)
        return 1

    plan = windows(start, end)
    print(f"Amazon vendor remittances: payments dated {start}..{end} "
          f"({len(plan)} window(s) of <= {MAX_WINDOW_DAYS} days)", flush=True)
    if args.dry_run:
        av.access_token()
        print("dry run: vendor token exchange OK; no remittance calls made, nothing written")
        return 0

    warehouse_db.init_db()
    conn = warehouse_db.connect()
    ensure_schema(conn)
    stamp = warehouse_db.now()
    try:
        result = run(conn, start, end, stamp, args.refetch_lines)
    except Exception as exc:  # noqa: BLE001
        conn.close()
        warehouse_db.log_sync(PLATFORM, stamp, 0, "error", str(exc)[:500])
        print(f"FAILED: {exc}", file=sys.stderr)
        return 1
    status = run_status(result)
    by_cat = conn.execute(
        "SELECT l.category, ROUND(SUM(l.amount_paid), 2) FROM amazon_vendor_remittance_lines l "
        "JOIN amazon_vendor_remittance r USING (unique_payment_id) "
        "WHERE r.payment_date >= ? AND r.payment_date <= ? GROUP BY 1 ORDER BY 2",
        (_iso(start), _iso(end, True))).fetchall()
    conn.close()
    msg = (f"{start}..{end}: {result['payments']} payments "
           f"({result['in_progress']} not yet SUCCESSFUL), lines fetched for "
           f"{result['lines_fetched_for']} ({result['lines']} lines)")
    if result["unreconciled"]:
        msg += f"; UNRECONCILED: {', '.join(result['unreconciled'][:10])}"
    warehouse_db.log_sync(PLATFORM, stamp, result["rows"], status, msg)
    print(f"  [{status}] {msg}")
    for cat, amt in by_cat:
        print(f"    {cat:<22} {amt or 0:>16,.2f}")
    return 0 if status == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
