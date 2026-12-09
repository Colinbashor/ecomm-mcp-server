r"""
Amazon SP-API flat-file (TSV) fee reports -> warehouse.

Pulls five asynchronous Reports API report types and lands each one into its
own table with a natural primary key, so a P&L can subtract real
referral/FBA/storage fees instead of guessing at them.

Reuses the same async request -> poll -> download SHAPE as
warehouse/connectors/amazon_ads.py, but these reports are flat TSV text, not
gzipped JSON, so parsing is header-driven: the header row is normalized
(lowercased, BOM/quotes stripped) and columns are looked up by name. That
makes the parser robust to Amazon reordering, renaming (hyphens vs
underscores), or adding columns between report versions — it will not break
just because a column moved.

Tables (one per report type):
  amazon_fee_preview          GET_FBA_ESTIMATED_FBA_FEES_TXT_DATA — a snapshot
                              of ESTIMATED per-unit referral + fulfillment
                              fees. This is an ESTIMATE, not what you were
                              actually charged; see amazon_economics_sync.py
                              for actuals via a different API.
  amazon_fba_storage_fees     GET_FBA_STORAGE_FEE_CHARGES_DATA — monthly,
                              per ASIN/fulfillment-center.
  amazon_fba_reimbursements   GET_FBA_REIMBURSEMENTS_DATA — Amazon paying you
                              back for lost/damaged inventory.
  amazon_fba_promotions       GET_FBA_FULFILLMENT_CUSTOMER_SHIPMENT_PROMOTION_DATA
  amazon_fulfilled_shipments  GET_AMAZON_FULFILLED_SHIPMENTS_DATA_GENERAL —
                              per-shipment sales + promo discounts. Also
                              carries `sales_channel` ('amazon.com' vs
                              'Non-Amazon' — the signal that a row is a
                              Multi-Channel Fulfillment, i.e. Amazon shipped
                              an order that was PLACED somewhere other than
                              Amazon; `fulfillment-channel` is always AFN on
                              every row here and can't tell you that) and,
                              when the order came from an integrated storefront
                              like Shopify, `shopify_order_name` parsed out of
                              the flat file's composite `merchant-order-id`
                              field (format 'Shopify <order-name> <order-id>' —
                              split on whitespace and take the middle token),
                              which lets you join an MCF shipment back to the
                              order in your own commerce `orders` table.

NOT INGESTED: the FBA inbound placement service fee has no Reports API report
type at all as of this writing (Seller Central UI download only).

GOTCHAS:
  - A report can come back CANCELLED instead of DONE/FAILED. For these
    reports that means "no data for the requested window" (e.g. a month that
    hasn't posted yet) — a normal, non-fatal empty result, not an error.
    `_create_and_download` returns None in that case.
  - Flat files are usually cp1252/latin-1, sometimes with a UTF-8 BOM —
    decode defensively (try utf-8-sig, then cp1252, then latin-1 with
    character replacement as a last resort).
  - Money/quantity fields can contain "--" for "no value" and thousands
    separators or a currency symbol — don't just `float()` them directly.
  - The header row is sometimes quoted and its casing/separator (hyphen vs
    underscore) can drift between report versions — always parse by
    normalized header name, never by column position.

AUTH: same SPAPI_* LWA credentials as amazon_orders.py — no new creds.

USAGE:
  python amazon_fees_sync.py                       # prior full Mon-Sun week
  python amazon_fees_sync.py --week 2026-06-22
  python amazon_fees_sync.py --only fee_preview,storage
  python amazon_fees_sync.py --week 2026-06-22 --only shipments --no-heal
  python amazon_fees_sync.py --week 2026-06-22 --collect   # poll pending ids only

SELF-HEAL: every week-mode request (reimbursements, promotions, shipments) is
recorded in `amazon_fees_coverage` — what was ASKED and what came back
(complete / empty / failed / pending). Each run then also retries up to
HEAL_LOOKBACK_WEEKS of recent weeks whose last attempt FAILED or is PENDING
(at most MAX_HEAL_ATTEMPTS each). Without this, a report that times out in Amazon's
queue loses its week permanently, because every run only asks for one week.
The heal keys on the coverage table, never on missing data rows: a quiet week
can legitimately return nothing and must not be re-requested forever. Weeks
with no coverage row (from before the table existed) are deliberately NOT
healed, so the first run after upgrading does not re-request all of history.
Pass --no-heal to request only the target week.

PENDING: a report we stopped waiting for is usually still being built, so it is
recorded `pending` with its Amazon report id and the next attempt POLLS that id
instead of requesting again (a new request only queues behind the old one).
`--collect` polls pending ids and nothing else; run it at the end of your weekly
job to pick up a slow report the same day. A FATAL reimbursements request is
retried once from the day before and trimmed back to the week (see the note at
WIDEN_ON_FATAL).
"""
from __future__ import annotations

import argparse
import csv
import gzip
import io
import os
import sqlite3
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from dotenv import load_dotenv

from warehouse import db as warehouse_db
from warehouse import net
from warehouse.connectors.amazon_orders import HOSTS, _access_token

load_dotenv()
DB = Path(os.environ.get("WAREHOUSE_DB", Path(__file__).resolve().parent / "warehouse.db"))

PLATFORM = "amazon_fees"

REQUIRED_ENV = ("SPAPI_CLIENT_ID", "SPAPI_CLIENT_SECRET", "SPAPI_REFRESH_TOKEN")

DDL = """
CREATE TABLE IF NOT EXISTS amazon_fee_preview (
    snapshot_date TEXT NOT NULL,
    sku           TEXT NOT NULL,
    fnsku         TEXT,
    asin          TEXT,
    product_name  TEXT,
    your_price    REAL,
    sales_price   REAL,
    estimated_fee_total               REAL,
    estimated_referral_fee_per_unit   REAL,
    expected_fulfillment_fee_per_unit REAL,
    currency      TEXT,
    synced_at     TEXT NOT NULL,
    PRIMARY KEY (snapshot_date, sku)
);
CREATE TABLE IF NOT EXISTS amazon_fba_storage_fees (
    month_of_charge    TEXT NOT NULL,
    fnsku              TEXT NOT NULL,
    fulfillment_center TEXT NOT NULL,
    asin               TEXT,
    product_name       TEXT,
    avg_qty_on_hand    REAL,
    estimated_monthly_storage_fee REAL,
    currency           TEXT,
    synced_at          TEXT NOT NULL,
    PRIMARY KEY (month_of_charge, fnsku, fulfillment_center)
);
CREATE TABLE IF NOT EXISTS amazon_fba_reimbursements (
    reimbursement_id TEXT NOT NULL,
    sku              TEXT NOT NULL,
    amazon_order_id  TEXT NOT NULL,
    approval_date    TEXT,
    reason           TEXT,
    fnsku            TEXT,
    asin             TEXT,
    amount_total     REAL,
    quantity_total   INTEGER,
    currency         TEXT,
    synced_at        TEXT NOT NULL,
    PRIMARY KEY (reimbursement_id, sku, amazon_order_id)
);
CREATE TABLE IF NOT EXISTS amazon_fba_promotions (
    shipment_item_id  TEXT NOT NULL,
    item_promotion_id TEXT NOT NULL,
    shipment_date     TEXT,
    amazon_order_id   TEXT,
    shipment_id       TEXT,
    description       TEXT,
    item_promotion_discount REAL,
    currency          TEXT,
    synced_at         TEXT NOT NULL,
    PRIMARY KEY (shipment_item_id, item_promotion_id)
);
CREATE TABLE IF NOT EXISTS amazon_fulfilled_shipments (
    shipment_item_id TEXT NOT NULL PRIMARY KEY,
    shipment_date    TEXT,
    purchase_date    TEXT,
    amazon_order_id  TEXT,
    shipment_id      TEXT,
    sku              TEXT,
    quantity         INTEGER,
    item_price       REAL,
    item_promo_discount     REAL,
    shipment_promo_discount REAL,
    currency         TEXT,
    sales_channel      TEXT,  -- 'amazon.com' vs 'Non-Amazon' — the MCF discriminator
                               -- (fulfillment-channel is AFN on every row and useless
                               -- for this — see module docstring)
    shopify_order_name TEXT,  -- parsed middle token of merchant-order-id when it's
                               -- the MCF composite 'Shopify <order-name> <order-id>';
                               -- joins your `orders` table's order_id. NULL otherwise.
    synced_at        TEXT NOT NULL
);
-- What was ASKED for each dated (week-mode) report, and what came back. The
-- self-heal keys on this, never on missing data rows: a quiet week can
-- legitimately return nothing, and that must not be re-requested forever.
CREATE TABLE IF NOT EXISTS amazon_fees_coverage (
    report          TEXT NOT NULL,  -- REPORTS key: shipments, promotions, ...
    week_start      TEXT NOT NULL,  -- Monday
    week_end        TEXT NOT NULL,  -- Sunday
    status          TEXT NOT NULL,  -- complete | empty (CANCELLED) | failed | pending
    rows_written    INTEGER NOT NULL DEFAULT 0,
    attempts        INTEGER NOT NULL DEFAULT 0,
    last_error      TEXT,
    last_attempt_at TEXT NOT NULL,
    report_id       TEXT,           -- set while status='pending': Amazon's report
                                    -- id, polled again instead of re-requested
    PRIMARY KEY (report, week_start)
);
"""

# Columns added to amazon_fees_coverage after its first release; an older
# table gets them in ensure_schema(). New columns go at the PHYSICAL end, so
# every INSERT here names its columns.
_COVERAGE_MIGRATIONS = ["report_id TEXT"]

# Flat-file reports (the fulfilled-shipments report especially) can sit in
# Amazon's queue far longer than 20 minutes when it is congested — the same
# behaviour as the Ads v3 reports. Override with AMAZON_FEES_REPORT_TIMEOUT_MIN.
REPORT_TIMEOUT_MIN = float(os.environ.get("AMAZON_FEES_REPORT_TIMEOUT_MIN", "60"))
POLL_SECONDS = 15

# Two ways a weekly fees run goes `degraded` that are NOT lost data:
#
# 1. A slow report is still being built. Amazon builds one
#    GET_AMAZON_FULFILLED_SHIPMENTS_DATA_GENERAL report at a time per seller,
#    and any other app on the account requesting it queues ahead of you, so a
#    report can finish well after REPORT_TIMEOUT_MIN. Requesting it again only
#    queues a duplicate behind the first. A timed-out report is therefore
#    recorded `pending` with its id and POLLED by the next attempt.
#
# 2. Reimbursements FATAL. Amazon can refuse a GET_FBA_REIMBURSEMENTS_DATA
#    request (FATAL, no error document) whose dataStartTime falls on the same
#    DATE as a report it built for the account within the last few hours, for
#    example one requested by another app. Overlapping windows are not the
#    trigger: a request starting one day earlier succeeds. So on a FATAL we ask
#    once more from the day before and keep only the rows dated inside the week.
WIDEN_ON_FATAL = {"reimbursements": "approval-date"}  # report -> its window's date column

# --collect polls pending report ids only: never a new request.
COLLECT_WAIT_MIN = float(os.environ.get("AMAZON_FEES_COLLECT_WAIT_MIN", "15"))


class ReportFatal(RuntimeError):
    """Amazon ended the report FATAL (for these reports: no error document)."""


class ReportStillQueued(TimeoutError):
    """We stopped waiting; the report is still in Amazon's queue under report_id."""

    def __init__(self, report_type: str, report_id: str, minutes: float):
        super().__init__(f"{report_type} did not finish in {minutes:g} min "
                         f"(report {report_id} left pending)")
        self.report_id = report_id


# Each run also re-requests recent weeks whose last attempt FAILED (timeout /
# FATAL / exception). Weeks with no coverage row predate the table and are not
# healed — re-requesting all history on first run is not the intent.
HEAL_LOOKBACK_WEEKS = 6
MAX_HEAL_ATTEMPTS = 4


def require_env() -> None:
    missing = [k for k in REQUIRED_ENV if not os.environ.get(k)]
    if missing:
        raise SystemExit(
            "amazon_fees_sync: missing required env var(s): "
            f"{', '.join(missing)}. Copy .env.example to .env and fill in the "
            "SP-API credentials (same ones amazon_orders.py uses)."
        )


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(DDL)
    existing = {c[1] for c in conn.execute("PRAGMA table_info(amazon_fees_coverage)")}
    with conn:
        for col_def in _COVERAGE_MIGRATIONS:
            if col_def.split()[0] not in existing:
                conn.execute(f"ALTER TABLE amazon_fees_coverage ADD COLUMN {col_def}")


# ---- report request / poll / download (TSV flat files) --------------------

def _create_and_download(host: str, report_type: str, start: str | None,
                          end: str | None, report_id: str | None = None,
                          wait_min: float | None = None) -> str | None:
    """Submit a report (or, given report_id, resume polling one already
    submitted), wait out the queue, return the decoded flat-file text.

    Returns None if Amazon CANCELS the report — for these fee reports that
    means "no data for the requested window", which is a normal, non-fatal
    outcome the caller decides how to handle (e.g. try an earlier window).
    Raises ReportFatal on FATAL and ReportStillQueued after `wait_min`
    (default REPORT_TIMEOUT_MIN) minutes.
    """
    headers = {"x-amz-access-token": _access_token(), "Content-Type": "application/json"}
    if report_id is None:
        body: dict = {"reportType": report_type,
                      "marketplaceIds": [os.environ["SPAPI_MARKETPLACE_ID"]]}
        if start and end:
            body["dataStartTime"] = f"{start}T00:00:00Z"
            body["dataEndTime"] = f"{end}T23:59:59Z"

        # net.request retries transport errors and 5xx on every call here. A
        # retried createReport that had in fact landed only queues a duplicate
        # report, which is harmless. 429 keeps its own handling just below.
        r = net.request("POST", f"{host}/reports/2021-06-30/reports", headers=headers,
                        json=body, timeout=60, retry_status=net.TRANSIENT_STATUS - {429})
        if r.status_code == 429:
            time.sleep(60)
            return _create_and_download(host, report_type, start, end, wait_min=wait_min)
        if r.status_code not in (200, 202):
            raise RuntimeError(f"{report_type} request {r.status_code}: {r.text[:200]}")
        report_id = r.json()["reportId"]

    minutes = REPORT_TIMEOUT_MIN if wait_min is None else wait_min
    doc_id = None
    for _ in range(max(1, int(minutes * 60 / POLL_SECONDS))):
        time.sleep(POLL_SECONDS)
        headers["x-amz-access-token"] = _access_token()
        st = net.request("GET", f"{host}/reports/2021-06-30/reports/{report_id}",
                         headers=headers, timeout=60).json()
        status = st.get("processingStatus")
        if status == "DONE":
            doc_id = st["reportDocumentId"]
            break
        if status == "CANCELLED":
            return None  # no data for this window — caller decides
        if status == "FATAL":
            raise ReportFatal(f"{report_type} failed: FATAL")
    if not doc_id:
        raise ReportStillQueued(report_type, report_id, minutes)

    doc = net.request("GET", f"{host}/reports/2021-06-30/documents/{doc_id}",
                      headers=headers, timeout=60).json()
    raw = net.request("GET", doc["url"], timeout=180).content
    if doc.get("compressionAlgorithm") == "GZIP":
        raw = gzip.GzipFile(fileobj=io.BytesIO(raw)).read()
    # Amazon flat files are usually cp1252/latin-1 with a UTF-8 BOM on some.
    for enc in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("latin-1", errors="replace")


def _rows(text: str):
    """Yield dict rows keyed by normalized header (lowercased, BOM/quotes stripped)."""
    rdr = csv.reader(io.StringIO(text), delimiter="\t")
    try:
        header = next(rdr)
    except StopIteration:
        return
    norm = [h.replace("﻿", "").strip().strip('"').strip().lower() for h in header]
    for row in rdr:
        if not any(c.strip() for c in row):
            continue
        yield {norm[i]: (row[i] if i < len(row) else "") for i in range(len(norm))}


def _keep_window(text: str, date_col: str, start: str, end: str) -> str:
    """The flat file with only the rows whose `date_col` falls on start..end
    (ISO dates, inclusive). A row with no date is kept: the report would have
    returned it for the narrower window too, and every table here upserts on
    its own key."""
    rdr = csv.reader(io.StringIO(text), delimiter="\t")
    try:
        header = next(rdr)
    except StopIteration:
        return text
    norm = [h.replace("﻿", "").strip().strip('"').strip().lower() for h in header]
    if date_col not in norm:
        raise RuntimeError(f"cannot trim to the week: no {date_col!r} column in the report")
    i = norm.index(date_col)
    out = io.StringIO()
    w = csv.writer(out, delimiter="\t", lineterminator="\n")
    w.writerow(header)
    for row in rdr:
        day = row[i][:10] if i < len(row) else ""
        if not day or start <= day <= end:
            w.writerow(row)
    return out.getvalue()


def _pick(d: dict, *names: str) -> str:
    for n in names:
        if n in d and d[n] not in (None, ""):
            return d[n]
    return ""


def _num(v) -> float:
    if v in (None, "", "--"):
        return 0.0
    try:
        return float(str(v).replace(",", "").replace("$", ""))
    except ValueError:
        return 0.0


def _int(v) -> int:
    return int(round(_num(v)))


# ---- per-report parsers ----------------------------------------------------

def parse_fee_preview(conn, text, stamp, snapshot_date, **_):
    out = []
    for d in _rows(text):
        sku = _pick(d, "sku", "seller-sku")
        if not sku:
            continue
        out.append((
            snapshot_date, sku, _pick(d, "fnsku"), _pick(d, "asin"),
            _pick(d, "product-name"),
            _num(_pick(d, "your-price")), _num(_pick(d, "sales-price")),
            _num(_pick(d, "estimated-fee-total")),
            _num(_pick(d, "estimated-referral-fee-per-unit")),
            _num(_pick(d, "expected-fulfillment-fee-per-unit")),
            _pick(d, "currency") or "USD", stamp,
        ))
    conn.executemany("INSERT OR REPLACE INTO amazon_fee_preview (snapshot_date, sku, fnsku, asin, product_name, your_price, sales_price, estimated_fee_total, estimated_referral_fee_per_unit, expected_fulfillment_fee_per_unit, currency, synced_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", out)
    return len(out)


def parse_storage(conn, text, stamp, **_):
    out = []
    for d in _rows(text):
        fnsku = _pick(d, "fnsku")
        moc = _pick(d, "month_of_charge", "month-of-charge")
        fc = _pick(d, "fulfillment_center", "fulfillment-center")
        if not fnsku or not moc:
            continue
        out.append((
            moc, fnsku, fc, _pick(d, "asin"), _pick(d, "product_name", "product-name"),
            _num(_pick(d, "average_quantity_on_hand", "average-quantity-on-hand")),
            _num(_pick(d, "estimated_monthly_storage_fee", "estimated-monthly-storage-fee")),
            _pick(d, "currency") or "USD", stamp,
        ))
    conn.executemany("INSERT OR REPLACE INTO amazon_fba_storage_fees (month_of_charge, fnsku, fulfillment_center, asin, product_name, avg_qty_on_hand, estimated_monthly_storage_fee, currency, synced_at) VALUES (?,?,?,?,?,?,?,?,?)", out)
    return len(out)


def parse_reimbursements(conn, text, stamp, **_):
    out = []
    for d in _rows(text):
        rid = _pick(d, "reimbursement-id")
        if not rid:
            continue
        out.append((
            rid, _pick(d, "sku"), _pick(d, "amazon-order-id"),
            _pick(d, "approval-date"), _pick(d, "reason"),
            _pick(d, "fnsku"), _pick(d, "asin"),
            _num(_pick(d, "amount-total")),
            _int(_pick(d, "quantity-reimbursed-total")),
            _pick(d, "currency-unit", "currency") or "USD", stamp,
        ))
    conn.executemany("INSERT OR REPLACE INTO amazon_fba_reimbursements (reimbursement_id, sku, amazon_order_id, approval_date, reason, fnsku, asin, amount_total, quantity_total, currency, synced_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)", out)
    return len(out)


def parse_promotions(conn, text, stamp, **_):
    out = []
    for d in _rows(text):
        sii = _pick(d, "shipment-item-id")
        pid = _pick(d, "item-promotion-id")
        if not sii or not pid:
            continue
        out.append((
            sii, pid, _pick(d, "shipment-date"), _pick(d, "amazon-order-id"),
            _pick(d, "shipment-id"), _pick(d, "description"),
            _num(_pick(d, "item-promotion-discount")),
            _pick(d, "currency") or "USD", stamp,
        ))
    conn.executemany("INSERT OR REPLACE INTO amazon_fba_promotions (shipment_item_id, item_promotion_id, shipment_date, amazon_order_id, shipment_id, description, item_promotion_discount, currency, synced_at) VALUES (?,?,?,?,?,?,?,?,?)", out)
    return len(out)


def _mcf_order_name(merchant_order_id: str) -> str | None:
    """MCF rows carry a composite 'Shopify <order-name> <order-id>' in
    merchant-order-id, not a plain id. Split on whitespace and take the
    middle token — the order NAME that joins your commerce `orders` table
    directly. Non-MCF rows carry a plain id (not 3 tokens) and return None."""
    parts = merchant_order_id.split()
    return parts[1] if len(parts) == 3 else None


_SHIPMENT_COLUMNS = [
    "shipment_item_id", "shipment_date", "purchase_date", "amazon_order_id",
    "shipment_id", "sku", "quantity", "item_price", "item_promo_discount",
    "shipment_promo_discount", "currency", "sales_channel",
    "shopify_order_name", "synced_at",
]


def parse_shipments(conn, text, stamp, **_):
    out = []
    for d in _rows(text):
        sii = _pick(d, "shipment-item-id")
        if not sii:
            continue
        row = {
            "shipment_item_id": sii,
            "shipment_date": _pick(d, "shipment-date"),
            "purchase_date": _pick(d, "purchase-date"),
            "amazon_order_id": _pick(d, "amazon-order-id"),
            "shipment_id": _pick(d, "shipment-id"),
            "sku": _pick(d, "sku"),
            "quantity": _int(_pick(d, "quantity-shipped", "quantity")),
            "item_price": _num(_pick(d, "item-price")),
            "item_promo_discount": _num(_pick(d, "item-promotion-discount")),
            "shipment_promo_discount": _num(_pick(d, "ship-promotion-discount")),
            "currency": _pick(d, "currency") or "USD",
            "sales_channel": _pick(d, "sales-channel"),
            "shopify_order_name": _mcf_order_name(_pick(d, "merchant-order-id")),
            "synced_at": stamp,
        }
        out.append(tuple(row[c] for c in _SHIPMENT_COLUMNS))
    placeholders = ",".join("?" * len(_SHIPMENT_COLUMNS))
    conn.executemany(
        f"INSERT OR REPLACE INTO amazon_fulfilled_shipments ({','.join(_SHIPMENT_COLUMNS)}) "
        f"VALUES ({placeholders})",
        out,
    )
    return len(out)


# report_type, mode, parser.  mode: "snapshot" (no dates), "week" (report week
# window), "monthly" (calendar-month window; storage fees post mid-month for
# the prior month, so we walk back until a month has posted).
REPORTS = {
    "fee_preview":    ("GET_FBA_ESTIMATED_FBA_FEES_TXT_DATA", "snapshot", parse_fee_preview),
    "storage":        ("GET_FBA_STORAGE_FEE_CHARGES_DATA", "monthly", parse_storage),
    "reimbursements": ("GET_FBA_REIMBURSEMENTS_DATA", "week", parse_reimbursements),
    "promotions":     ("GET_FBA_FULFILLMENT_CUSTOMER_SHIPMENT_PROMOTION_DATA", "week", parse_promotions),
    "shipments":      ("GET_AMAZON_FULFILLED_SHIPMENTS_DATA_GENERAL", "week", parse_shipments),
}


def record_coverage(conn: sqlite3.Connection, report: str, week_start: str,
                    week_end: str, status: str, rows: int, error: str | None,
                    stamp: str, report_id: str | None = None) -> None:
    """Upsert what one week-mode request returned; `attempts` counts every try.
    report_id is kept only for a `pending` week (still in Amazon's queue)."""
    conn.execute(
        "INSERT INTO amazon_fees_coverage (report, week_start, week_end, status, "
        "rows_written, attempts, last_error, last_attempt_at, report_id) "
        "VALUES (?,?,?,?,?,1,?,?,?) "
        "ON CONFLICT(report, week_start) DO UPDATE SET week_end=excluded.week_end, "
        "status=excluded.status, rows_written=excluded.rows_written, "
        "attempts=amazon_fees_coverage.attempts + 1, last_error=excluded.last_error, "
        "last_attempt_at=excluded.last_attempt_at, report_id=excluded.report_id",
        (report, week_start, week_end, status, rows, error, stamp, report_id),
    )


def heal_weeks(conn: sqlite3.Connection, report: str, monday: date,
               lookback: int = HEAL_LOOKBACK_WEEKS,
               max_attempts: int = MAX_HEAL_ATTEMPTS) -> list[date]:
    """Mondays in the `lookback` weeks before `monday` whose last request for
    `report` FAILED or is still PENDING, and that have not used up their
    attempts. `monday` itself is excluded — the run requests it anyway."""
    floor = (monday - timedelta(weeks=lookback)).isoformat()
    rows = conn.execute(
        "SELECT week_start FROM amazon_fees_coverage WHERE report = ? "
        "AND status IN ('failed', 'pending') "
        "AND attempts < ? AND week_start >= ? AND week_start < ? ORDER BY week_start",
        (report, max_attempts, floor, monday.isoformat()),
    ).fetchall()
    return [date.fromisoformat(r[0]) for r in rows]


def pending_weeks(conn: sqlite3.Connection, report: str, monday: date,
                  lookback: int = HEAL_LOOKBACK_WEEKS) -> list[tuple[date, str]]:
    """(Monday, report_id) of every PENDING week up to and including `monday`:
    what --collect polls. No attempt cap: polling an id asks Amazon for nothing new."""
    floor = (monday - timedelta(weeks=lookback)).isoformat()
    rows = conn.execute(
        "SELECT week_start, report_id FROM amazon_fees_coverage WHERE report = ? "
        "AND status = 'pending' AND report_id IS NOT NULL "
        "AND week_start >= ? AND week_start <= ? ORDER BY week_start",
        (report, floor, monday.isoformat()),
    ).fetchall()
    return [(date.fromisoformat(r[0]), r[1]) for r in rows]


def _pending_id(conn: sqlite3.Connection, report: str, week_start: str) -> str | None:
    row = conn.execute(
        "SELECT report_id FROM amazon_fees_coverage WHERE report = ? AND week_start = ? "
        "AND status = 'pending'", (report, week_start)).fetchone()
    return row[0] if row else None


def fetch_week(host: str, report: str, report_type: str, ws: str, we: str,
               report_id: str | None = None) -> str | None:
    """One week of a week-mode report.

    A `report_id` (a pending week) is polled, never re-requested: asking again
    only queues a duplicate behind it. If that report ended FATAL, ask afresh.
    A FATAL on a report in WIDEN_ON_FATAL is retried once from the day before
    `ws` and trimmed back to ws..we (see the note at WIDEN_ON_FATAL).
    """
    if report_id is not None:
        try:
            return _create_and_download(host, report_type, ws, we, report_id=report_id)
        except ReportFatal:
            print(f"    {report} [{ws}..{we}]: pending report {report_id} ended FATAL; "
                  "requesting afresh", flush=True)
    try:
        return _create_and_download(host, report_type, ws, we)
    except ReportFatal:
        date_col = WIDEN_ON_FATAL.get(report)
        if date_col is None:
            raise
        wide = (date.fromisoformat(ws) - timedelta(days=1)).isoformat()
        print(f"    {report} [{ws}..{we}]: FATAL; retrying from {wide} and trimming "
              f"to the week on {date_col}", flush=True)
        text = _create_and_download(host, report_type, wide, we)
        return None if text is None else _keep_window(text, date_col, ws, we)


def _month_windows(monday: date, back: int = 3) -> list[tuple[str, str]]:
    """Calendar-month (start, end) windows: the report week's month, then earlier."""
    windows = []
    y, m = monday.year, monday.month
    for _ in range(back):
        first = date(y, m, 1)
        nxt = date(y + (m == 12), (m % 12) + 1, 1)
        last = nxt - timedelta(days=1)
        windows.append((first.isoformat(), last.isoformat()))
        y, m = (y - 1, 12) if m == 1 else (y, m - 1)
    return windows


def _run_week(conn: sqlite3.Connection, k: str, wk: date, label: str, stamp: str,
              snapshot_date: str, errors: list[str], fetch) -> int:
    """Fetch one week via `fetch(ws, we)`, store it, record what came back in
    amazon_fees_coverage, and return the rows written. Failures are appended
    to `errors`, never raised: one report must not kill the batch."""
    report_type, _, parser = REPORTS[k]
    ws, we = wk.isoformat(), (wk + timedelta(days=6)).isoformat()
    try:
        text = fetch(ws, we)
        n = 0
        with conn:  # rows + coverage commit together
            if text is not None:
                n = parser(conn, text, stamp, snapshot_date=snapshot_date)
            record_coverage(conn, k, ws, we,
                            "complete" if text is not None else "empty", n, None, stamp)
        print(f"    {label} ({report_type}): {n} rows [{ws}..{we}]", flush=True)
        return n
    except ReportStillQueued as e:
        # Not lost: Amazon is still building it. Keep the id so the next
        # attempt (--collect, or the next run's heal) polls it, not re-asks.
        with conn:
            record_coverage(conn, k, ws, we, "pending", 0, str(e)[:300], stamp,
                            report_id=e.report_id)
        errors.append(f"{k} {ws}: {str(e)[:120]}")
        print(f"    {label} ({report_type}): PENDING [{ws}..{we}] {e}", flush=True)
    except Exception as e:  # noqa: BLE001 — one report must not kill the batch
        with conn:
            record_coverage(conn, k, ws, we, "failed", 0, str(e)[:300], stamp)
        errors.append(f"{k} {ws}: {str(e)[:120]}")
        print(f"    {label} ({report_type}): FAILED [{ws}..{we}] {str(e)[:150]}", flush=True)
    return 0


def collect(conn: sqlite3.Connection, monday: date,
            which: list[str]) -> tuple[int, int, list[str]]:
    """Poll only the reports left PENDING up to `monday` (never a new request).
    Returns (pending_count, rows_written, error_messages)."""
    snapshot_date = date.today().isoformat()
    host = HOSTS[os.environ.get("SPAPI_REGION", "NA").upper()]
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    todo = [(k, wk, rid) for k in which if REPORTS[k][1] == "week"
            for wk, rid in pending_weeks(conn, k, monday)]
    total = 0
    errors: list[str] = []
    for k, wk, rid in todo:
        report_type = REPORTS[k][0]
        total += _run_week(
            conn, k, wk, f"{k} (collect)", stamp, snapshot_date, errors,
            lambda ws, we, rt=report_type, rid=rid: _create_and_download(
                host, rt, ws, we, report_id=rid, wait_min=COLLECT_WAIT_MIN))
    return len(todo), total, errors


def sync(conn: sqlite3.Connection, monday: date, which: list[str],
         heal: bool = True) -> tuple[int, list[str]]:
    """Run the chosen report(s) for the Mon-Sun week starting `monday`.

    Week-mode reports also re-request recent FAILED weeks (see heal_weeks)
    unless `heal` is False. Each week is requested in its own try, so one
    timeout cannot kill the batch, and every attempt lands in
    amazon_fees_coverage. Returns (rows_written, error_messages)."""
    snapshot_date = date.today().isoformat()
    host = HOSTS[os.environ.get("SPAPI_REGION", "NA").upper()]
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")

    total = 0
    errors: list[str] = []
    for k in which:
        report_type, mode, parser = REPORTS[k]
        if mode == "week":
            mondays = heal_weeks(conn, k, monday) + [monday] if heal else [monday]
            for wk in mondays:
                rid = _pending_id(conn, k, wk.isoformat())
                total += _run_week(
                    conn, k, wk, k if wk == monday else f"{k} (heal)", stamp,
                    snapshot_date, errors,
                    lambda ws, we, k=k, rt=report_type, rid=rid: fetch_week(
                        host, k, rt, ws, we, report_id=rid))
            continue

        try:
            if mode == "snapshot":
                windows = [(None, None)]
            else:
                windows = _month_windows(monday)  # month of the week, then earlier

            n, used = 0, None
            for ws, we in windows:
                text = _create_and_download(host, report_type, ws, we)
                if text is None:
                    continue  # CANCELLED = no data for this window; try the next
                with conn:
                    n = parser(conn, text, stamp, snapshot_date=snapshot_date)
                used = f"{ws}..{we}" if ws else "snapshot"
                break

            total += n
            if used is None:
                print(f"    {k} ({report_type}): no data in any window", flush=True)
            else:
                print(f"    {k} ({report_type}): {n} rows [{used}]", flush=True)
        except Exception as e:  # noqa: BLE001 — one report must not kill the batch
            errors.append(f"{k}: {str(e)[:120]}")
            print(f"    {k} ({report_type}): FAILED {str(e)[:150]}", flush=True)
    return total, errors


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--week", help="Monday of the report week (default: prior complete week)")
    p.add_argument("--only", help="comma list: " + ",".join(REPORTS))
    p.add_argument("--no-heal", action="store_true",
                   help="skip retrying recent weeks whose last attempt failed or is pending")
    p.add_argument("--collect", action="store_true",
                   help="only poll reports left PENDING by an earlier run (never a new "
                        "request); no sync_log row when nothing is pending")
    args = p.parse_args()

    require_env()

    if args.week:
        monday = date.fromisoformat(args.week)
        if monday.weekday() != 0:
            raise SystemExit("Report weeks start on Monday.")
    else:
        today = date.today()
        monday = today - timedelta(days=today.weekday()) - timedelta(weeks=1)

    which = [k.strip() for k in args.only.split(",")] if args.only else list(REPORTS)
    for k in which:
        if k not in REPORTS:
            raise SystemExit(f"unknown report {k!r}; choose from {list(REPORTS)}")

    warehouse_db.init_db()
    started = warehouse_db.now()
    conn = sqlite3.connect(DB, timeout=warehouse_db.BUSY_TIMEOUT_SECONDS)
    ensure_schema(conn)

    if args.collect:
        pending, total, errors = collect(conn, monday, which)
        conn.close()
        if not pending:
            print("Amazon fees --collect: nothing pending (no API call, no sync_log row)")
            return 0
        # Still pending is Amazon's queue, not a fault: degraded, exit 0. The
        # next run's heal polls the same id again.
        status = "ok" if not errors else "degraded"
        warehouse_db.log_sync(PLATFORM, started, total, status, "collect: " + (
            "; ".join(errors) or f"{pending} pending resolved"))
        print(f"Amazon fees --collect: wrote {total} rows from {pending} pending "
              f"report(s) [{status}]")
        return 0

    total, errors = sync(conn, monday, which, heal=not args.no_heal)
    conn.close()

    status = "ok" if not errors else ("error" if total == 0 else "degraded")
    warehouse_db.log_sync(PLATFORM, started, total, status, "; ".join(errors))
    print(f"Amazon fees: wrote {total} rows for week {monday.isoformat()} [{status}]"
          + (f" ({len(errors)} report(s) failed)" if errors else ""))
    # A "degraded" run (some reports failed, some rows still landed) is a
    # success for automation purposes — the failing report names are in
    # sync_log. Only a run that wrote NOTHING is a hard failure.
    return 1 if status == "error" else 0


if __name__ == "__main__":
    raise SystemExit(main())
