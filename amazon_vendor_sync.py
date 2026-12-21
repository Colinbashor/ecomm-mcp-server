r"""
Amazon Vendor Central (1P) Retail Analytics -> warehouse.

A vendor sells to Amazon wholesale; Amazon then sells to shoppers. The
seller-side scripts (amazon_traffic_sync.py, connectors/amazon_orders.py, ...)
see none of that, because those sales happen in Amazon's account, not the vendor's.
This script pulls the four Vendor Retail Analytics reports, daily per ASIN:

  --only key   report type                                  tables
  sales        GET_VENDOR_SALES_REPORT                      amazon_vendor_sales_daily (+_total)
  traffic      GET_VENDOR_TRAFFIC_REPORT                    amazon_vendor_traffic_daily (+_total)
  inventory    GET_VENDOR_INVENTORY_REPORT                  amazon_vendor_inventory_daily (+_total)
  net_ppm      GET_VENDOR_NET_PURE_PRODUCT_MARGIN_REPORT    amazon_vendor_net_ppm_daily (+_total)

`<table>_total` is the report's own account-level aggregate section, stored as
Amazon returned it (its sums matched the per-ASIN rows exactly on 2026-11-30).
`amazon_vendor_coverage` records, PER DAY, what was ASKED and what came back.
It is the resume marker; absence of rows never is (AGENTS.md data rule 6).

!! Vendor numbers are AMAZON'S retail sales of stock it bought from the vendor. They
!! are never added to Shopify, seller (`orders` platform 'amazon') or Triple
!! Whale numbers. Sales and inventory also carry the distributor view and
!! selling program they were asked for, and rows of different views are
!! different measurements of overlapping sales: never sum across them either.

Report behaviour this script is built around (all verified live 2026-11-30;
see docs/amazon-vendor.md for the evidence):
  * DAY period, at most 15 days per request (a longer range is FATAL). We ask
    for MAX_DAYS_PER_REPORT at a time.
  * A range that runs past the last PUBLISHED day is FATAL "not yet
    available" for the whole request, not a short pull. We step the end date
    back one day at a time (MAX_STEP_BACK) and record the dropped days as
    `not_published` in coverage, so the next run asks again.
  * A start before the lookback floor is FATAL "prohibited date range". Those
    days are recorded `out_of_range` and --resume never re-asks them.
  * Reports are dense: every ASIN gets a row every day, zeros included.

AUTH: SPAPI_CLIENT_ID / SPAPI_CLIENT_SECRET (shared with the seller scripts) +
SPAPI_VENDOR_REFRESH_TOKEN (vendor only) + SPAPI_MARKETPLACE_ID / SPAPI_REGION.
Never the seller SPAPI_REFRESH_TOKEN. See warehouse/amazon_vendor.py.

USAGE:
  python amazon_vendor_sync.py                         # trailing 14 published days, all four
  python amazon_vendor_sync.py --dry-run               # plan + token check, no reports, no writes
  python amazon_vendor_sync.py --only sales,traffic --days 28
  python amazon_vendor_sync.py --start 2024-01-01 --end 2024-03-31 --resume   # backfill
  python amazon_vendor_sync.py --distributor-view SOURCING --only sales
  python amazon_vendor_sync.py --selling-program BUSINESS --only sales
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
import time
from collections import deque
from dataclasses import dataclass, replace
from datetime import date, timedelta

from dotenv import load_dotenv

from warehouse import amazon_vendor as av
from warehouse import db as warehouse_db

load_dotenv()

PLATFORM_PREFIX = "amazon_vendor"      # sync_log platform = amazon_vendor_<key>
MAX_DAYS_PER_REPORT = 14               # Amazon's cap for DAY is 15
# Days between a day ending and Amazon publishing it. On Monday 2026-11-30 the
# reports said lastUpdatedDate 2026-11-27; see docs/amazon-vendor.md.
DEFAULT_LAG_DAYS = 3
DEFAULT_DAYS = 14
MAX_STEP_BACK = 7                      # unpublished days to peel off one request
DEFAULT_IN_FLIGHT = 4
EXIT_PAUSE = 75
# A day whose per-ASIN sum differs from the aggregate by more than this is
# recorded `mismatch` (not complete). Measured: exact agreement.
RECON_TOLERANCE = 0.01

DISTRIBUTOR_VIEWS = ("MANUFACTURING", "SOURCING")
SELLING_PROGRAMS = ("RETAIL", "BUSINESS", "FRESH")


@dataclass(frozen=True)
class Field:
    json_key: str
    column: str
    kind: str      # 'int' | 'real' | 'money' (money -> amount here, code in `currency`)


@dataclass(frozen=True)
class Family:
    key: str
    report_type: str
    agg_key: str
    asin_key: str
    table: str
    has_view: bool           # takes distributorView + sellingProgram
    fields: tuple[Field, ...]
    recon: str | None        # json key reconciled between the two sections


def _f(json_key: str, column: str, kind: str) -> Field:
    return Field(json_key, column, kind)


FAMILIES: dict[str, Family] = {
    "sales": Family(
        "sales", "GET_VENDOR_SALES_REPORT", "salesAggregate", "salesByAsin",
        "amazon_vendor_sales_daily", True,
        (
            # NULL, not 0, when the view does not report it: SOURCING has no
            # ordered* measures at all.
            _f("orderedRevenue", "ordered_revenue", "money"),
            _f("orderedUnits", "ordered_units", "int"),
            _f("shippedRevenue", "shipped_revenue", "money"),
            _f("shippedCogs", "shipped_cogs", "money"),
            _f("shippedUnits", "shipped_units", "int"),
            _f("customerReturns", "customer_returns", "int"),
        ),
        "shippedUnits"),
    "traffic": Family(
        "traffic", "GET_VENDOR_TRAFFIC_REPORT", "trafficAggregate", "trafficByAsin",
        "amazon_vendor_traffic_daily", False,
        (_f("glanceViews", "glance_views", "int"),),
        "glanceViews"),
    "inventory": Family(
        "inventory", "GET_VENDOR_INVENTORY_REPORT", "inventoryAggregate", "inventoryByAsin",
        "amazon_vendor_inventory_daily", True,
        (
            # Rates arrive as FRACTIONS (0.0012 = 0.12 %): named *_frac.
            _f("sourceableProductOutOfStockRate", "sourceable_oos_rate_frac", "real"),
            _f("procurableProductOutOfStockRate", "procurable_oos_rate_frac", "real"),
            _f("openPurchaseOrderUnits", "open_po_units", "int"),
            _f("receiveFillRate", "receive_fill_rate_frac", "real"),
            _f("averageVendorLeadTimeDays", "avg_vendor_lead_time_days", "real"),
            _f("sellThroughRate", "sell_through_rate_frac", "real"),
            _f("unfilledCustomerOrderedUnits", "unfilled_customer_ordered_units", "int"),
            _f("vendorConfirmationRate", "vendor_confirmation_rate_frac", "real"),
            _f("netReceivedInventoryCost", "net_received_inventory_cost", "money"),
            _f("netReceivedInventoryUnits", "net_received_inventory_units", "int"),
            _f("sellableOnHandInventoryCost", "sellable_on_hand_cost", "money"),
            _f("sellableOnHandInventoryUnits", "sellable_on_hand_units", "int"),
            _f("unsellableOnHandInventoryCost", "unsellable_on_hand_cost", "money"),
            _f("unsellableOnHandInventoryUnits", "unsellable_on_hand_units", "int"),
            _f("aged90PlusDaysSellableInventoryCost", "aged_90plus_sellable_cost", "money"),
            _f("aged90PlusDaysSellableInventoryUnits", "aged_90plus_sellable_units", "int"),
            _f("unhealthyInventoryCost", "unhealthy_inventory_cost", "money"),
            _f("unhealthyInventoryUnits", "unhealthy_inventory_units", "int"),
        ),
        "sellableOnHandInventoryUnits"),
    "net_ppm": Family(
        "net_ppm", "GET_VENDOR_NET_PURE_PRODUCT_MARGIN_REPORT",
        "netPureProductMarginAggregate", "netPureProductMarginByAsin",
        "amazon_vendor_net_ppm_daily", False,
        # A margin RATIO as a fraction: average it (revenue-weighted), never sum.
        (_f("netPureProductMargin", "net_ppm_frac", "real"),),
        None),
}

_SQL_TYPE = {"int": "INTEGER", "real": "REAL", "money": "REAL"}


def _view_cols(fam: Family) -> list[str]:
    return ["distributor_view", "selling_program"] if fam.has_view else []


def _has_money(fam: Family) -> bool:
    return any(f.kind == "money" for f in fam.fields)


def _ddl(fam: Family, total: bool) -> str:
    table = fam.table + ("_total" if total else "")
    key = ["date"] + ([] if total else ["asin"]) + _view_cols(fam)
    cols = [("date", "TEXT NOT NULL")]
    if not total:
        cols.append(("asin", "TEXT NOT NULL"))
    cols += [(c, "TEXT NOT NULL") for c in _view_cols(fam)]
    cols += [(f.column, _SQL_TYPE[f.kind]) for f in fam.fields]
    if _has_money(fam):
        cols.append(("currency", "TEXT"))
    cols += [("last_updated_date", "TEXT"), ("report_id", "TEXT"),
             ("synced_at", "TEXT NOT NULL")]
    body = ",\n    ".join(f"{n} {t}" for n, t in cols)
    return (f"CREATE TABLE IF NOT EXISTS {table} (\n    {body},\n"
            f"    PRIMARY KEY ({', '.join(key)})\n);")


COVERAGE_DDL = """
CREATE TABLE IF NOT EXISTS amazon_vendor_coverage (
    report            TEXT NOT NULL,   -- --only key: sales | traffic | inventory | net_ppm
    options_key       TEXT NOT NULL,   -- 'MANUFACTURING/RETAIL' for sales+inventory, '' otherwise
    date              TEXT NOT NULL,   -- the day ASKED for
    status            TEXT NOT NULL,   -- complete | not_published | missing | mismatch | out_of_range | cancelled
    asin_rows         INTEGER,         -- per-ASIN rows stored for this day
    agg_value         REAL,            -- recon measure, aggregate section
    asin_value        REAL,            -- recon measure, summed per-ASIN rows
    report_id         TEXT,
    last_updated_date TEXT,            -- reportSpecification.lastUpdatedDate
    attempts          INTEGER NOT NULL DEFAULT 1,
    message           TEXT,
    synced_at         TEXT NOT NULL,
    PRIMARY KEY (report, options_key, date)
);
"""

# Statuses that mean "asking again cannot change the answer" for --resume.
SETTLED = ("complete", "out_of_range")


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Create every table; add measure columns a table from an older version
    lacks (a new field in FAMILIES lands as an ALTER, never a rebuild)."""
    for fam in FAMILIES.values():
        for total in (False, True):
            conn.execute(_ddl(fam, total))
            table = fam.table + ("_total" if total else "")
            have = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
            for f in fam.fields:
                if f.column not in have:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {f.column} {_SQL_TYPE[f.kind]}")
            if _has_money(fam) and "currency" not in have:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN currency TEXT")
    conn.executescript(COVERAGE_DDL)


# ---- pure helpers ------------------------------------------------------------

def options_for(fam: Family, view: str, program: str) -> dict:
    opts = {"reportPeriod": "DAY"}
    if fam.has_view:
        opts.update(distributorView=view, sellingProgram=program)
    return opts


def options_key(fam: Family, view: str, program: str) -> str:
    return f"{view}/{program}" if fam.has_view else ""


def days_between(start: date, end: date) -> list[date]:
    return [start + timedelta(days=i) for i in range((end - start).days + 1)]


def chunk_days(days: list[date], size: int = MAX_DAYS_PER_REPORT) -> list[tuple[date, date]]:
    """Contiguous runs of `days`, each split into <= size-day requests,
    newest first (the most useful data lands first in a long backfill)."""
    runs: list[list[date]] = []
    for d in sorted(set(days)):
        if runs and d - runs[-1][-1] == timedelta(days=1):
            runs[-1].append(d)
        else:
            runs.append([d])
    out = []
    for run in runs:
        for i in range(0, len(run), size):
            part = run[i:i + size]
            out.append((part[0], part[-1]))
    return sorted(out, reverse=True)


def default_window(today: date, days: int, lag: int = DEFAULT_LAG_DAYS) -> tuple[date, date]:
    end = today - timedelta(days=lag)
    return end - timedelta(days=days - 1), end


def _num(v, kind: str):
    if v is None:
        return None
    if kind == "money":
        v = v.get("amount") if isinstance(v, dict) else v
        return None if v is None else float(v)
    return int(v) if kind == "int" else float(v)


def _currency(rec: dict, fam: Family) -> str | None:
    codes = {rec[f.json_key].get("currencyCode") for f in fam.fields
             if f.kind == "money" and isinstance(rec.get(f.json_key), dict)}
    codes.discard(None)
    if len(codes) > 1:
        raise ValueError(f"{fam.key}: mixed currencies in one row: {sorted(codes)}")
    return codes.pop() if codes else None


def shape_rows(fam: Family, data: dict, view: str, program: str,
               report_id: str, stamp: str) -> tuple[list[dict], list[dict], str | None]:
    """Report document -> (per-ASIN rows, aggregate rows, lastUpdatedDate)."""
    spec = data.get("reportSpecification") or {}
    last_updated = spec.get("lastUpdatedDate")

    def row(rec: dict, with_asin: bool) -> dict:
        r = {"date": rec.get("startDate")}
        if with_asin:
            r["asin"] = rec.get("asin") or ""
        if fam.has_view:
            r["distributor_view"], r["selling_program"] = view, program
        for f in fam.fields:
            r[f.column] = _num(rec.get(f.json_key), f.kind)
        if _has_money(fam):
            r["currency"] = _currency(rec, fam)
        r.update(last_updated_date=last_updated, report_id=report_id, synced_at=stamp)
        return r

    asin_rows = [row(x, True) for x in data.get(fam.asin_key) or [] if x.get("asin")]
    agg_rows = [row(x, False) for x in data.get(fam.agg_key) or []]
    return asin_rows, agg_rows, last_updated


def day_verdicts(fam: Family, asked: list[date], asin_rows: list[dict],
                 agg_rows: list[dict]) -> dict[str, dict]:
    """Per asked day: status + recon numbers. Pure, so the rule is testable."""
    col = next((f.column for f in fam.fields if f.json_key == fam.recon), None)
    out = {}
    for d in asked:
        ds = d.isoformat()
        aggs = [r for r in agg_rows if r["date"] == ds]
        asins = [r for r in asin_rows if r["date"] == ds]
        agg_v = sum((r[col] or 0) for r in aggs) if col and aggs else None
        asin_v = sum((r[col] or 0) for r in asins) if col and asins else None
        if not aggs and not asins:
            status = "missing"
        elif col and agg_v is not None and asin_v is not None and \
                abs(agg_v - asin_v) > max(1.0, RECON_TOLERANCE * abs(agg_v)):
            status = "mismatch"
        else:
            status = "complete"
        out[ds] = {"status": status, "asin_rows": len(asins),
                   "agg_value": agg_v, "asin_value": asin_v}
    return out


# ---- writes --------------------------------------------------------------------

def _insert(conn: sqlite3.Connection, table: str, rows: list[dict]) -> None:
    if not rows:
        return
    cols = list(rows[0].keys())
    conn.executemany(
        f"INSERT OR REPLACE INTO {table} ({', '.join(cols)}) "
        f"VALUES ({', '.join('?' for _ in cols)})",
        [tuple(r[c] for c in cols) for r in rows])


def record_coverage(conn: sqlite3.Connection, report: str, okey: str, ds: str,
                    status: str, stamp: str, *, asin_rows=None, agg_value=None,
                    asin_value=None, report_id=None, last_updated=None,
                    message=None) -> None:
    prior = conn.execute(
        "SELECT attempts FROM amazon_vendor_coverage WHERE report=? AND options_key=? AND date=?",
        (report, okey, ds)).fetchone()
    attempts = (prior[0] + 1) if prior else 1
    conn.execute(
        """INSERT OR REPLACE INTO amazon_vendor_coverage
           (report, options_key, date, status, asin_rows, agg_value, asin_value,
            report_id, last_updated_date, attempts, message, synced_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
        (report, okey, ds, status, asin_rows, agg_value, asin_value, report_id,
         last_updated, attempts, message, stamp))


def store_report(conn: sqlite3.Connection, fam: Family, view: str, program: str,
                 start: date, end: date, data: dict, report_id: str,
                 stamp: str) -> dict[str, dict]:
    """Write one finished report and its per-day coverage in ONE transaction.

    Returned days are replaced wholesale (delete, then insert), so an ASIN
    that drops out of a restated day does not linger with stale numbers."""
    asked = days_between(start, end)
    asin_rows, agg_rows, last_updated = shape_rows(fam, data, view, program, report_id, stamp)
    asked_set = {d.isoformat() for d in asked}
    asin_rows = [r for r in asin_rows if r["date"] in asked_set]
    agg_rows = [r for r in agg_rows if r["date"] in asked_set]
    verdicts = day_verdicts(fam, asked, asin_rows, agg_rows)
    okey = options_key(fam, view, program)
    returned = sorted({r["date"] for r in asin_rows} | {r["date"] for r in agg_rows})
    vwhere, vargs = "", []
    if fam.has_view:
        vwhere, vargs = " AND distributor_view=? AND selling_program=?", [view, program]
    with conn:
        for ds in returned:
            conn.execute(f"DELETE FROM {fam.table} WHERE date=?{vwhere}", [ds, *vargs])
            conn.execute(f"DELETE FROM {fam.table}_total WHERE date=?{vwhere}", [ds, *vargs])
        _insert(conn, fam.table, asin_rows)
        _insert(conn, f"{fam.table}_total", agg_rows)
        for ds, v in verdicts.items():
            record_coverage(conn, fam.key, okey, ds, v["status"], stamp,
                            asin_rows=v["asin_rows"], agg_value=v["agg_value"],
                            asin_value=v["asin_value"], report_id=report_id,
                            last_updated=last_updated)
    return verdicts


def settled_days(conn: sqlite3.Connection, fam: Family, okey: str,
                 days: list[date]) -> set[str]:
    if not days:
        return set()
    rows = conn.execute(
        f"""SELECT date FROM amazon_vendor_coverage
            WHERE report=? AND options_key=? AND date BETWEEN ? AND ?
              AND status IN ({','.join('?' for _ in SETTLED)})""",
        (fam.key, okey, min(days).isoformat(), max(days).isoformat(), *SETTLED)).fetchall()
    return {r[0] for r in rows}


# ---- the request pool ----------------------------------------------------------

@dataclass(frozen=True)
class Request:
    fam: Family
    start: date
    end: date
    stepped_back: int = 0


@dataclass
class Tally:
    days: dict          # date -> status
    errors: list
    rows: int = 0


def run_pool(conn: sqlite3.Connection, requests_: list[Request], view: str, program: str,
             stamp: str, tallies: dict[str, Tally], *, max_in_flight: int = DEFAULT_IN_FLIGHT,
             timeout_min: int = av.DEFAULT_TIMEOUT_MIN, sleep=None,
             clock=None) -> None:
    """Keep up to max_in_flight reports queued at Amazon at once, store each as
    it finishes. Every finished report commits on its own, so an interrupted
    backfill keeps everything already stored and --resume skips it."""
    sleep = sleep or time.sleep     # resolved per call, so a patched time.sleep applies
    clock = clock or time.time
    queue = deque(requests_)
    inflight: dict[str, tuple[Request, float]] = {}

    def note(req: Request, ds: str, status: str, message: str | None = None) -> None:
        okey = options_key(req.fam, view, program)
        with conn:
            record_coverage(conn, req.fam.key, okey, ds, status, stamp, message=message)
        tallies[req.fam.key].days[ds] = status

    while queue or inflight:
        while queue and len(inflight) < max_in_flight:
            req = queue.popleft()
            try:
                rid = av.create_report(req.fam.report_type, req.start.isoformat(),
                                       req.end.isoformat(),
                                       options_for(req.fam, view, program))
            except Exception as exc:  # noqa: BLE001 -- one request must not sink the rest
                tallies[req.fam.key].errors.append(f"{req.start}..{req.end}: {exc}")
                continue
            print(f"    {req.fam.key} {req.start}..{req.end}: queued report {rid}", flush=True)
            inflight[rid] = (req, clock())
        if not inflight:
            continue
        sleep(av.POLL_EVERY_SEC)
        for rid, (req, t0) in list(inflight.items()):
            label = f"{req.fam.key} {req.start}..{req.end}"
            try:
                status, doc_id = av.check_report(req.fam.report_type, rid)
                if status == "PENDING":
                    if clock() - t0 > timeout_min * 60:
                        del inflight[rid]
                        tallies[req.fam.key].errors.append(f"{label}: timed out ({rid})")
                    continue
                del inflight[rid]
                data = av.download_document(doc_id)
                verdicts = store_report(conn, req.fam, view, program, req.start, req.end,
                                        data, rid, stamp)
                t = tallies[req.fam.key]
                for ds, v in verdicts.items():
                    t.days[ds] = v["status"]
                    t.rows += v["asin_rows"]
                done = sum(v["status"] == "complete" for v in verdicts.values())
                print(f"    {label}: {done}/{len(verdicts)} days, "
                      f"{sum(v['asin_rows'] for v in verdicts.values())} asin rows", flush=True)
            except av.ReportNotYetAvailable:
                inflight.pop(rid, None)
                note(req, req.end.isoformat(), "not_published",
                     "report FATAL: data not yet available")
                if req.end > req.start and req.stepped_back < MAX_STEP_BACK:
                    print(f"    {label}: {req.end} not published yet; asking again without it",
                          flush=True)
                    queue.appendleft(replace(req, end=req.end - timedelta(days=1),
                                             stepped_back=req.stepped_back + 1))
                else:
                    for d in days_between(req.start, req.end - timedelta(days=1)):
                        note(req, d.isoformat(), "not_published",
                             "gave up stepping back; ask again next run")
            except av.ReportOutOfRange as exc:
                inflight.pop(rid, None)
                print(f"    {label}: before the lookback floor", flush=True)
                for d in days_between(req.start, req.end):
                    note(req, d.isoformat(), "out_of_range", str(exc)[:300])
            except av.ReportCancelled as exc:
                inflight.pop(rid, None)
                for d in days_between(req.start, req.end):
                    note(req, d.isoformat(), "cancelled", str(exc)[:300])
            except Exception as exc:  # noqa: BLE001 -- recorded, the run goes on
                inflight.pop(rid, None)
                tallies[req.fam.key].errors.append(f"{label}: {str(exc)[:300]}")
                print(f"    {label}: FAILED {str(exc)[:200]}", flush=True)


def family_status(t: Tally, asked: int) -> tuple[str, str]:
    """sync_log status + message for one family. Pure.

    error    : any request raised (ours, or a FATAL we do not understand)
    degraded : a day asked for did not come back complete (not published,
               missing, mismatch, cancelled), or nothing was written at all
    ok       : every asked day is complete or before the lookback floor"""
    by: dict[str, list[str]] = {}
    for ds, st in sorted(t.days.items()):
        by.setdefault(st, []).append(ds)
    complete = len(by.get("complete", []))
    parts = [f"{complete}/{asked} days complete", f"{t.rows} asin rows"]
    for st in ("not_published", "missing", "mismatch", "cancelled", "out_of_range"):
        if by.get(st):
            ds = by[st]
            span = ds[0] if len(ds) == 1 else f"{ds[0]}..{ds[-1]} ({len(ds)})"
            parts.append(f"{st}: {span}")
    if t.errors:
        parts.append("errors: " + "; ".join(t.errors)[:250])
        return "error", ", ".join(parts)
    bad = [s for s in ("not_published", "missing", "mismatch", "cancelled") if by.get(s)]
    unasked = asked - len(t.days)
    if unasked > 0:
        parts.append(f"{unasked} days never answered")
    if bad or unasked > 0 or (asked and t.rows == 0 and not by.get("out_of_range")):
        return "degraded", ", ".join(parts)
    return "ok", ", ".join(parts)


def exit_code(statuses: list[str], allow_partial: bool) -> int:
    if "error" in statuses:
        return 1
    if "degraded" in statuses and not allow_partial:
        return EXIT_PAUSE
    return 0


def print_totals(conn: sqlite3.Connection, fams: list[Family], view: str, program: str,
                 start: date, end: date) -> None:
    vwhere, vargs = "", []
    for fam in fams:
        if fam.has_view:
            vwhere, vargs = " AND distributor_view=? AND selling_program=?", [view, program]
        else:
            vwhere, vargs = "", []
        args = [start.isoformat(), end.isoformat(), *vargs]
        t = f"{fam.table}_total"
        if fam.key == "sales":
            r = conn.execute(
                f"SELECT COUNT(*), SUM(ordered_revenue), SUM(ordered_units), SUM(shipped_revenue),"
                f" SUM(shipped_cogs), SUM(shipped_units), SUM(customer_returns) FROM {t}"
                f" WHERE date BETWEEN ? AND ?{vwhere}", args).fetchone()
            print(f"  sales {view}/{program}: {r[0]} days, ordered ${r[1] or 0:,.2f} / "
                  f"{r[2] or 0:,} units, shipped ${r[3] or 0:,.2f} (COGS ${r[4] or 0:,.2f}) / "
                  f"{r[5] or 0:,} units, returns {r[6] or 0:,}")
        elif fam.key == "traffic":
            r = conn.execute(f"SELECT COUNT(*), SUM(glance_views) FROM {t}"
                             f" WHERE date BETWEEN ? AND ?", args).fetchone()
            print(f"  traffic: {r[0]} days, {r[1] or 0:,} glance views")
        elif fam.key == "inventory":
            r = conn.execute(
                f"SELECT date, sellable_on_hand_units, sellable_on_hand_cost, open_po_units"
                f" FROM {t} WHERE date BETWEEN ? AND ?{vwhere} ORDER BY date DESC LIMIT 1",
                args).fetchone()
            if r:
                print(f"  inventory {view}/{program}: on {r[0]} sellable on hand "
                      f"{r[1] or 0:,} units (${r[2] or 0:,.2f}), open PO units {r[3] or 0:,}")
        elif fam.key == "net_ppm":
            r = conn.execute(f"SELECT COUNT(*), MIN(net_ppm_frac), MAX(net_ppm_frac) FROM {t}"
                             f" WHERE date BETWEEN ? AND ?", args).fetchone()
            if r[0]:
                print(f"  net_ppm: {r[0]} days, daily account margin {r[1]:.1%}..{r[2]:.1%}")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0],
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--only", default=",".join(FAMILIES),
                   help=f"comma list of {', '.join(FAMILIES)} (default: all)")
    p.add_argument("--days", type=int, default=DEFAULT_DAYS,
                   help=f"trailing published days to pull (default {DEFAULT_DAYS}); "
                        "ignored with --start")
    p.add_argument("--start", help="first day YYYY-MM-DD (with --end: an explicit window)")
    p.add_argument("--end", help="last day YYYY-MM-DD (default: today minus "
                                 f"{DEFAULT_LAG_DAYS} days)")
    p.add_argument("--resume", action="store_true",
                   help="skip days coverage already records complete or out_of_range")
    p.add_argument("--distributor-view", default="MANUFACTURING", choices=DISTRIBUTOR_VIEWS,
                   help="sales + inventory only (default MANUFACTURING)")
    p.add_argument("--selling-program", default="RETAIL", choices=SELLING_PROGRAMS,
                   help="sales + inventory only (default RETAIL)")
    p.add_argument("--max-in-flight", type=int, default=DEFAULT_IN_FLIGHT,
                   help=f"reports queued at Amazon at once (default {DEFAULT_IN_FLIGHT})")
    p.add_argument("--allow-partial", action="store_true",
                   help=f"exit 0 instead of {EXIT_PAUSE} when a day is not published yet")
    p.add_argument("--dry-run", action="store_true",
                   help="print the plan and check the vendor token; no reports, no writes")
    args = p.parse_args(argv)

    keys = [k.strip() for k in args.only.split(",") if k.strip()]
    unknown = [k for k in keys if k not in FAMILIES]
    if unknown:
        p.error(f"unknown --only value(s): {', '.join(unknown)}")
    fams = [FAMILIES[k] for k in keys]

    today = date.today()
    if args.start:
        start = date.fromisoformat(args.start)
        end = date.fromisoformat(args.end) if args.end else today - timedelta(days=DEFAULT_LAG_DAYS)
    else:
        start, end = default_window(today, args.days)
        if args.end:
            end = date.fromisoformat(args.end)
            start = end - timedelta(days=args.days - 1)
    if end >= today:
        end = today - timedelta(days=1)   # today is never published
    if start > end:
        p.error(f"empty window {start}..{end}")
    view, program = args.distributor_view, args.selling_program

    missing = av.missing_env()
    if missing:
        print(f"amazon_vendor_sync: missing env var(s) {', '.join(missing)}; skipping. "
              "See docs/amazon-vendor.md#setup.", file=sys.stderr)
        return 1

    window = days_between(start, end)
    conn = None
    if args.dry_run:
        if warehouse_db.DB_PATH.exists():
            conn = warehouse_db.connect_readonly()
    else:
        warehouse_db.init_db()
        conn = warehouse_db.connect()
        ensure_schema(conn)

    plan: dict[str, list[Request]] = {}
    for fam in fams:
        okey = options_key(fam, view, program)
        wanted = window
        if args.resume and conn is not None:
            try:
                done = settled_days(conn, fam, okey, window)
            except sqlite3.OperationalError:
                done = set()   # dry run against a DB that has never had this script
            wanted = [d for d in window if d.isoformat() not in done]
        plan[fam.key] = [Request(fam, s, e) for s, e in chunk_days(wanted)]

    print(f"Amazon vendor reports {start}..{end} ({len(window)} days), "
          f"view {view}/{program} for sales+inventory", flush=True)
    for fam in fams:
        reqs = plan[fam.key]
        asked = sum((r.end - r.start).days + 1 for r in reqs)
        print(f"  {fam.key}: {len(reqs)} report(s), {asked} day(s)"
              + (f" ({len(window) - asked} already settled)" if args.resume else ""), flush=True)

    if args.dry_run:
        av.access_token()
        print("dry run: vendor token exchange OK; nothing requested, nothing written")
        if conn is not None:
            conn.close()
        return 0

    stamp = warehouse_db.now()
    started = stamp
    tallies = {fam.key: Tally(days={}, errors=[]) for fam in fams}
    try:
        run_pool(conn, [r for fam in fams for r in plan[fam.key]], view, program, stamp,
                 tallies, max_in_flight=args.max_in_flight)
    except Exception as exc:  # noqa: BLE001 -- e.g. the token exchange itself
        for fam in fams:
            tallies[fam.key].errors.append(str(exc)[:300])
        print(f"FAILED: {exc}", file=sys.stderr)

    statuses = []
    for fam in fams:
        asked = sum((r.end - r.start).days + 1 for r in plan[fam.key])
        status, message = family_status(tallies[fam.key], asked)
        if not asked:
            status, message = "ok", "nothing to do: every day already settled (--resume)"
        okey = options_key(fam, view, program)
        message = f"{start}..{end}{' ' + okey if okey else ''}: {message}"
        warehouse_db.log_sync(f"{PLATFORM_PREFIX}_{fam.key}", started,
                              tallies[fam.key].rows, status, message)
        statuses.append(status)
        print(f"  [{status}] {fam.key}: {message}", flush=True)

    print("Totals stored for the window (account aggregate section):")
    print_totals(conn, fams, view, program, start, end)
    conn.close()
    code = exit_code(statuses, args.allow_partial)
    if code == EXIT_PAUSE:
        print(f"    (degraded, exit {EXIT_PAUSE}: recorded in amazon_vendor_coverage; "
              "the next run asks for those days again)", flush=True)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
