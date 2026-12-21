r"""
Amazon Vendor Central weekly analytics -> warehouse (Data Kiosk, vendorAnalytics 2024-09-30).

Per ASIN per week, the vendor metrics the Retail Analytics reports do NOT carry:
vendor-funded contra-COGS per unit (the co-op / allowance accrual rate),
average sales discount, replenishment and fast-track availability, sell-through,
Amazon's confirmation / fill / lead-time view of the vendor as a supplier, lost
featured offer -- plus the catalog attributes Amazon holds for each ASIN
(the vendor's SKU as `modelNumber`, UPC, EAN, parent ASIN).

Endpoints (Data Kiosk API 2023-11-15, vendor token):
  POST /dataKiosk/2023-11-15/queries                 one GraphQL query -> queryId
  GET  /dataKiosk/2023-11-15/queries/{queryId}       poll to DONE / FATAL / CANCELLED
  GET  /dataKiosk/2023-11-15/documents/{documentId}  presigned URL -> JSONL, one line per week

Tables:
  amazon_vendor_kiosk_weekly        week x ASIN (manufacturing view)
  amazon_vendor_kiosk_weekly_total  week, the view's own account totals
  amazon_vendor_catalog             ASIN -> SKU (modelNumber), UPC, EAN, parent, title; latest non-empty value kept
  amazon_vendor_kiosk_coverage      every week asked for and what came back

Query rules learned live 2026-12-01 (each was a FATAL or a 400 first):
  * one query may select ONE view (manufacturingView OR sourcingView);
  * putting vendorCode in groupByKey disables contra-COGS, sales discount,
    net PPM, shipped COGS and every sourcing metric -- never select it;
  * forecasting metrics exist only at DAY granularity (the forecast lives in
    amazon_vendor_forecast_sync.py instead);
  * contraCogs and salesDiscount (the dollar totals) come back NULL at every
    grain tried; contraCogsPerUnit and averageSalesDiscount are populated, so
    the dollar estimate here is per-unit x shipped units (`est_*` columns).
  * startDate may be no more than two years ago;
  * the productAvailability group (inventory, ROOS, fast track, sell-through)
    exists only for the last 8 weeks, current week included: older weeks are
    queried without it and store those columns NULL.

USAGE:
  python amazon_vendor_kiosk_sync.py                     # last 4 complete Sun-Sat weeks
  python amazon_vendor_kiosk_sync.py --dry-run           # query plan + token check; no queries, no writes
  python amazon_vendor_kiosk_sync.py --start 2024-12-08 --resume   # backfill (2-year floor), restartable
"""
from __future__ import annotations

import argparse
import gzip
import json
import sqlite3
import sys
import time
from datetime import date, datetime, timedelta, timezone

from dotenv import load_dotenv

from warehouse import amazon_vendor as av
from warehouse import db as warehouse_db
from warehouse import net

load_dotenv()

PLATFORM = "amazon_vendor_kiosk"
API = "/dataKiosk/2023-11-15"
DEFAULT_WEEKS = 4
WEEKS_PER_QUERY = 13
LAG_DAYS = 3            # a week is asked for only once its Saturday is >= 3 days old
FLOOR_DAYS = 728        # "start date must be no more than two years ago", a day of slack
POLL_EVERY_SEC = 20
TIMEOUT_MIN = 45

_MONEY = "{ amount currencyCode }"
_UNITS = "{ units value { amount currencyCode } }"
# "Weekly Inventory data is only available for 8 weeks, including the current
# week" (FATAL, 2026-12-01). It covers the WHOLE productAvailability group --
# ROOS, fast track and sell-through too, tested one group at a time on a
# June 2025 week; sourcing, costs, orders and traffic all worked. So that
# group is asked for only inside the window; older weeks store it NULL (the
# daily inventory report keeps inventory history).
INVENTORY_WEEKS = 8
_AVAILABILITY = (f"productAvailability {{ sourceableROOS ultraFastTrack sellThroughRate "
                 f"sellableInTransitInventory sellableOnHandInventory {_UNITS} "
                 f"unhealthyInventory {_UNITS} aged90DaysSellableInventory {_UNITS} }}")


def metrics_block(inventory: bool) -> str:
    return f"""
  costs {{ contraCogsPerUnit {_MONEY} averageSalesDiscount {_MONEY} netPPM shippedCogs {_MONEY} }}
  shippedOrders {{ shippedUnitsWithRevenue {_UNITS} averageSellingPrice {_MONEY} }}
  orders {{ netOrderedGMS {_MONEY} orderedUnitsWithRevenue {_UNITS} unfilledOrderedUnits }}
  {_AVAILABILITY if inventory else ''}
  sourcing {{ confirmedUnits vendorConfirmationRate receivedFillRate overallVendorLeadTime
    procurableProductOOS openPurchaseOrderQuantity netReceived {_UNITS} }}
  traffic {{ glanceViews lostFeaturedOffer }}
  customerSatisfaction {{ customerReturns }}
"""


CATALOG = ("asin parentAsin upc ean modelNumber productTitle brand brandCode "
           "manufacturerCode replenishmentCategory releaseDate")


def build_query(start: date, end: date, inventory: bool = True) -> str:
    m = metrics_block(inventory)
    return (
        "query { analytics_vendorAnalytics_2024_09_30 { "
        f'manufacturingView(startDate: "{start.isoformat()}", endDate: "{end.isoformat()}", '
        "aggregateBy: WEEK) { startDate endDate marketplaceId "
        f"totals {{ {m} }} "
        f"metrics {{ groupByKey {{ {CATALOG} }} metrics {{ {m} }} }} "
        "} } }")


def inventory_floor(today: date) -> date:
    """First Sunday whose week may carry weekly inventory: the current week
    counts as one of the eight."""
    this_sunday = today - timedelta(days=(today.weekday() + 1) % 7)
    return this_sunday - timedelta(weeks=INVENTORY_WEEKS - 1)


# Shared metric columns: (column, path into the metrics object). Rates are
# fractions (0.0139 = 1.39 %), named *_frac (AGENTS.md data rule 7).
METRIC_COLS: list[tuple[str, str, str]] = [
    ("contra_cogs_per_unit", "REAL", "costs.contraCogsPerUnit.amount"),
    ("avg_sales_discount_per_unit", "REAL", "costs.averageSalesDiscount.amount"),
    ("net_ppm_frac", "REAL", "costs.netPPM"),
    ("shipped_cogs", "REAL", "costs.shippedCogs.amount"),
    ("shipped_units", "INTEGER", "shippedOrders.shippedUnitsWithRevenue.units"),
    ("shipped_revenue", "REAL", "shippedOrders.shippedUnitsWithRevenue.value.amount"),
    ("avg_selling_price", "REAL", "shippedOrders.averageSellingPrice.amount"),
    ("net_ordered_gms", "REAL", "orders.netOrderedGMS.amount"),
    ("ordered_units", "INTEGER", "orders.orderedUnitsWithRevenue.units"),
    ("ordered_revenue", "REAL", "orders.orderedUnitsWithRevenue.value.amount"),
    ("unfilled_ordered_units", "INTEGER", "orders.unfilledOrderedUnits"),
    ("sourceable_roos_frac", "REAL", "productAvailability.sourceableROOS"),
    ("ultra_fast_track_frac", "REAL", "productAvailability.ultraFastTrack"),
    ("sell_through_frac", "REAL", "productAvailability.sellThroughRate"),
    ("sellable_in_transit_units", "INTEGER", "productAvailability.sellableInTransitInventory"),
    ("sellable_on_hand_units", "INTEGER", "productAvailability.sellableOnHandInventory.units"),
    ("sellable_on_hand_cost", "REAL", "productAvailability.sellableOnHandInventory.value.amount"),
    ("unhealthy_units", "INTEGER", "productAvailability.unhealthyInventory.units"),
    ("unhealthy_cost", "REAL", "productAvailability.unhealthyInventory.value.amount"),
    ("aged_90d_units", "INTEGER", "productAvailability.aged90DaysSellableInventory.units"),
    ("aged_90d_cost", "REAL", "productAvailability.aged90DaysSellableInventory.value.amount"),
    ("confirmed_units", "INTEGER", "sourcing.confirmedUnits"),
    ("vendor_confirmation_frac", "REAL", "sourcing.vendorConfirmationRate"),
    ("received_fill_frac", "REAL", "sourcing.receivedFillRate"),
    ("vendor_lead_time_days", "REAL", "sourcing.overallVendorLeadTime"),
    ("procurable_oos_frac", "REAL", "sourcing.procurableProductOOS"),
    ("open_po_units", "INTEGER", "sourcing.openPurchaseOrderQuantity"),
    ("net_received_units", "INTEGER", "sourcing.netReceived.units"),
    ("net_received_cost", "REAL", "sourcing.netReceived.value.amount"),
    ("glance_views", "INTEGER", "traffic.glanceViews"),
    ("lost_featured_offer_frac", "REAL", "traffic.lostFeaturedOffer"),
    ("customer_returns", "INTEGER", "customerSatisfaction.customerReturns"),
]
_METRIC_DDL = ",\n    ".join(f"{c} {t}" for c, t, _ in METRIC_COLS)

DDL = f"""
CREATE TABLE IF NOT EXISTS amazon_vendor_kiosk_weekly (
    week_start   TEXT NOT NULL,
    week_end     TEXT NOT NULL,
    asin         TEXT NOT NULL,
    {_METRIC_DDL},
    est_contra_cogs        REAL,
    est_sales_discount     REAL,
    currency     TEXT,
    query_id     TEXT,
    synced_at    TEXT NOT NULL,
    PRIMARY KEY (week_start, asin)
);
CREATE TABLE IF NOT EXISTS amazon_vendor_kiosk_weekly_total (
    week_start   TEXT PRIMARY KEY,
    week_end     TEXT NOT NULL,
    {_METRIC_DDL},
    est_contra_cogs        REAL,
    est_sales_discount     REAL,
    currency     TEXT,
    query_id     TEXT,
    synced_at    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS amazon_vendor_catalog (
    asin                   TEXT PRIMARY KEY,
    parent_asin            TEXT,
    model_number           TEXT,
    upc                    TEXT,
    ean                    TEXT,
    product_title          TEXT,
    brand                  TEXT,
    brand_code             TEXT,
    manufacturer_code      TEXT,
    replenishment_category TEXT,
    release_date           TEXT,
    first_seen_week        TEXT,
    last_seen_week         TEXT,
    synced_at              TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS amazon_vendor_kiosk_coverage (
    week_start   TEXT PRIMARY KEY,
    week_end     TEXT NOT NULL,
    status       TEXT NOT NULL,
    asin_rows    INTEGER,
    query_id     TEXT,
    synced_at    TEXT NOT NULL
);
"""
CATALOG_MAP = [("parent_asin", "parentAsin"), ("model_number", "modelNumber"), ("upc", "upc"),
               ("ean", "ean"), ("product_title", "productTitle"), ("brand", "brand"),
               ("brand_code", "brandCode"), ("manufacturer_code", "manufacturerCode"),
               ("replenishment_category", "replenishmentCategory"), ("release_date", "releaseDate")]


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(DDL)
    bare = "\n".join(line.split("--", 1)[0] for line in DDL.splitlines())
    for stmt in bare.split(";"):
        if "CREATE TABLE" not in stmt:
            continue
        table = stmt.split("EXISTS", 1)[1].split("(", 1)[0].strip()
        have = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        for line in stmt.split("(", 1)[1].splitlines():
            line = line.strip().rstrip(",")
            if not line or line.upper().startswith("PRIMARY KEY") or line == ")":
                continue
            name, decl = line.split(None, 1)
            if name not in have:
                decl = decl.replace("PRIMARY KEY", "").replace("NOT NULL", "").strip()
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
    conn.commit()


# ---- pure shaping -----------------------------------------------------------

def _dig(obj, path: str):
    for part in path.split("."):
        if not isinstance(obj, dict):
            return None
        obj = obj.get(part)
    return obj


def _currency(m: dict) -> str | None:
    for _, _, path in METRIC_COLS:
        if path.endswith(".amount"):
            c = _dig(m, path.rsplit(".", 1)[0] + ".currencyCode")
            if c:
                return c
    return None


def metric_row(m: dict) -> dict:
    row = {col: _dig(m, path) for col, _, path in METRIC_COLS}
    # The dollar totals Amazon would not return: per-unit average x units.
    units = row["shipped_units"]
    row["est_contra_cogs"] = (round(row["contra_cogs_per_unit"] * units, 2)
                              if row["contra_cogs_per_unit"] is not None and units is not None else None)
    row["est_sales_discount"] = (round(row["avg_sales_discount_per_unit"] * units, 2)
                                 if row["avg_sales_discount_per_unit"] is not None
                                 and units is not None else None)
    row["currency"] = _currency(m)
    return row


def _clean(v):
    return None if v in (None, "", "UNKNOWN") else v


def week_rows(view: dict, query_id: str, stamp: str) -> tuple[dict, list[dict], list[dict]]:
    """One manufacturingView line -> (total row, ASIN rows, catalog rows)."""
    ws, we = view["startDate"], view["endDate"]
    base = {"week_start": ws, "week_end": we, "query_id": query_id, "synced_at": stamp}
    total = {**base, **metric_row(view.get("totals") or {})}
    rows, cat = [], []
    for g in view.get("metrics") or []:
        key = g.get("groupByKey") or {}
        asin = _clean(key.get("asin"))
        if not asin:
            continue
        rows.append({**base, "asin": asin, **metric_row(g.get("metrics") or {})})
        cat.append({"asin": asin, **{col: _clean(key.get(src)) for col, src in CATALOG_MAP},
                    "week": ws})
    return total, rows, cat


def parse_document(raw: bytes) -> list[dict]:
    if raw[:2] == b"\x1f\x8b":
        raw = gzip.decompress(raw)
    return [json.loads(line) for line in raw.decode("utf-8").splitlines() if line.strip()]


# ---- weeks ------------------------------------------------------------------------

def last_complete_saturday(today: date) -> date:
    d = today - timedelta(days=LAG_DAYS)
    while d.weekday() != 5:
        d -= timedelta(days=1)
    return d


def weeks_between(start: date, end_saturday: date) -> list[date]:
    """Sundays from the week containing `start` through the week ending `end_saturday`."""
    s = start - timedelta(days=(start.weekday() + 1) % 7)
    out = []
    while s + timedelta(days=6) <= end_saturday:
        out.append(s)
        s += timedelta(days=7)
    return out


def chunks(sundays: list[date], inv_floor: date | None = None) -> list[list[date]]:
    """Runs of consecutive weeks, at most WEEKS_PER_QUERY each (a gap from
    --resume starts a new query rather than re-asking the weeks between).
    A run never straddles `inv_floor`: weeks on either side need different
    queries (with / without inventory fields)."""
    out: list[list[date]] = []
    for s in sundays:
        same_side = inv_floor is None or not out or ((out[-1][-1] >= inv_floor) == (s >= inv_floor))
        if out and len(out[-1]) < WEEKS_PER_QUERY and (s - out[-1][-1]).days == 7 and same_side:
            out[-1].append(s)
        else:
            out.append([s])
    return out


# ---- writes ---------------------------------------------------------------------

def _upsert(conn, table: str, rows: list[dict]) -> None:
    if not rows:
        return
    cols = list(rows[0].keys())
    conn.executemany(
        f"INSERT OR REPLACE INTO {table} ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})",
        [tuple(r[c] for c in cols) for r in rows])


def store_week(conn: sqlite3.Connection, total: dict, rows: list[dict], cat: list[dict],
               stamp: str) -> int:
    """Replace one week's ASIN rows wholesale; merge catalog attributes,
    keeping a stored value when this week's is empty (Amazon blanks fields
    on some rows, e.g. productTitle)."""
    with conn:
        conn.execute("DELETE FROM amazon_vendor_kiosk_weekly WHERE week_start=?",
                     (total["week_start"],))
        _upsert(conn, "amazon_vendor_kiosk_weekly", rows)
        _upsert(conn, "amazon_vendor_kiosk_weekly_total", [total])
        cols = [c for c, _ in CATALOG_MAP]
        for c in cat:
            conn.execute(
                f"""INSERT INTO amazon_vendor_catalog (asin, {', '.join(cols)},
                        first_seen_week, last_seen_week, synced_at)
                    VALUES (?, {', '.join('?' for _ in cols)}, ?, ?, ?)
                    ON CONFLICT(asin) DO UPDATE SET
                    {', '.join(f'{x} = COALESCE(excluded.{x}, {x})' for x in cols)},
                    first_seen_week = MIN(first_seen_week, excluded.first_seen_week),
                    last_seen_week = MAX(last_seen_week, excluded.last_seen_week),
                    synced_at = excluded.synced_at""",
                (c["asin"], *(c[x] for x in cols), c["week"], c["week"], stamp))
    return 1 + len(rows)


def record_coverage(conn, week: date, status: str, asin_rows: int | None, query_id: str | None,
                    stamp: str) -> None:
    with conn:
        conn.execute(
            """INSERT OR REPLACE INTO amazon_vendor_kiosk_coverage
               (week_start, week_end, status, asin_rows, query_id, synced_at)
               VALUES (?,?,?,?,?,?)""",
            (week.isoformat(), (week + timedelta(days=6)).isoformat(), status, asin_rows,
             query_id, stamp))


def covered_weeks(conn) -> set[str]:
    return {r[0] for r in conn.execute(
        "SELECT week_start FROM amazon_vendor_kiosk_coverage WHERE status = 'complete'")}


# ---- API ------------------------------------------------------------------------

class QueryFatal(RuntimeError):
    pass


def create_query(query: str, sleep=time.sleep) -> str:
    """createQuery refills at about one a minute (burst 15). net.request's
    short backoff does not outlast an empty bucket, so a 429 that survives it
    gets one-minute waits, as createReport does (warehouse/amazon_vendor.py)."""
    for attempt in range(av.CREATE_ATTEMPTS):
        resp = net.request("POST", f"{av.host()}{API}/queries", headers=av._headers(),
                           json={"query": query}, timeout=60)
        if resp.status_code == 429 and attempt < av.CREATE_ATTEMPTS - 1:
            sleep(60)
            continue
        if resp.status_code not in (200, 202):
            raise RuntimeError(f"createQuery HTTP {resp.status_code}: {resp.text[:300]}")
        return resp.json()["queryId"]
    raise RuntimeError("createQuery throttled (429) after retries")


def _document(doc_id: str) -> bytes:
    meta = av.get_json(f"{API}/documents/{doc_id}")
    resp = net.request("GET", meta["documentUrl"], timeout=300)
    if resp.status_code != 200:
        raise RuntimeError(f"Data Kiosk document download HTTP {resp.status_code}")
    return resp.content


def run_query(query: str, sleep=time.sleep) -> tuple[str, list[dict]]:
    """Submit, poll, download. DONE without a document means no data for the
    range (Data Kiosk's documented behaviour), returned as an empty list."""
    qid = create_query(query)
    deadline = time.time() + TIMEOUT_MIN * 60
    while time.time() < deadline:
        sleep(POLL_EVERY_SEC)
        st = av.get_json(f"{API}/queries/{qid}")
        ps = st.get("processingStatus")
        if ps == "DONE":
            doc = st.get("dataDocumentId")
            return qid, (parse_document(_document(doc)) if doc else [])
        if ps in ("FATAL", "CANCELLED"):
            reason = ps
            if st.get("errorDocumentId"):
                try:
                    reason = _document(st["errorDocumentId"]).decode("utf-8", "replace")[:500]
                except Exception as exc:  # noqa: BLE001 -- best-effort reason
                    reason = f"{ps}; could not read error document: {exc}"
            raise QueryFatal(f"Data Kiosk query {qid} {ps}: {reason}")
    raise TimeoutError(f"Data Kiosk query {qid} did not finish within {TIMEOUT_MIN} min")


def run(conn: sqlite3.Connection, sundays: list[date], stamp: str, runner=None,
        today: date | None = None) -> dict:
    runner = runner or run_query
    floor = inventory_floor(today or datetime.now(timezone.utc).date())
    out = {"weeks_ok": [], "weeks_missing": [], "rows": 0}
    for chunk in chunks(sundays, floor):
        start, end = chunk[0], chunk[-1] + timedelta(days=6)
        qid, lines = runner(build_query(start, end, inventory=start >= floor))
        got: dict[str, dict] = {}
        for line in lines:
            if isinstance(line, dict) and line.get("startDate"):
                got[line["startDate"]] = line
        for s in chunk:
            view = got.get(s.isoformat())
            if view is None:
                record_coverage(conn, s, "missing", None, qid, stamp)
                out["weeks_missing"].append(s.isoformat())
                continue
            total, rows, cat = week_rows(view, qid, stamp)
            out["rows"] += store_week(conn, total, rows, cat, stamp)
            record_coverage(conn, s, "complete", len(rows), qid, stamp)
            out["weeks_ok"].append(s.isoformat())
        print(f"    weeks {start}..{end}: {sum(1 for s in chunk if s.isoformat() in got)}"
              f"/{len(chunk)} returned (query {qid})", flush=True)
    return out


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--weeks", type=int, default=DEFAULT_WEEKS,
                   help=f"trailing complete Sun-Sat weeks (default {DEFAULT_WEEKS}); ignored with --start")
    p.add_argument("--start", help="first week: the Sun-Sat week containing this date (2-year floor)")
    p.add_argument("--end", help="last week: the latest complete week ending on or before this date")
    p.add_argument("--resume", action="store_true",
                   help="skip weeks amazon_vendor_kiosk_coverage already records complete")
    p.add_argument("--dry-run", action="store_true",
                   help="print the query plan and check the vendor token; no queries, no writes")
    args = p.parse_args(argv)

    today = datetime.now(timezone.utc).date()
    last_sat = last_complete_saturday(today)
    if args.end:
        e = date.fromisoformat(args.end)
        while e.weekday() != 5:
            e -= timedelta(days=1)
        last_sat = min(last_sat, e)
    start = (date.fromisoformat(args.start) if args.start
             else last_sat - timedelta(days=7 * args.weeks - 1))
    floor = today - timedelta(days=FLOOR_DAYS)
    if start < floor:
        start = floor + timedelta(days=(6 - floor.weekday()) % 7)  # next Sunday on/after the floor
        print(f"  start clamped to {start} (Data Kiosk's 2-year floor)", flush=True)
    sundays = weeks_between(start, last_sat)
    if not sundays:
        p.error(f"no complete week between {start} and {last_sat}")

    missing = av.missing_env()
    if missing:
        print(f"amazon_vendor_kiosk_sync: missing env var(s) {', '.join(missing)}; skipping. "
              "See docs/amazon-vendor.md#setup.", file=sys.stderr)
        return 1

    conn = None
    if args.resume:
        if args.dry_run:
            ro = warehouse_db.connect_readonly()
            try:
                done = covered_weeks(ro)
            except sqlite3.OperationalError:
                done = set()
            ro.close()
        else:
            warehouse_db.init_db()
            conn = warehouse_db.connect()
            ensure_schema(conn)
            done = covered_weeks(conn)
        sundays = [s for s in sundays if s.isoformat() not in done]
    plan = chunks(sundays, inventory_floor(today))
    print(f"Amazon vendor Data Kiosk: {len(sundays)} week(s) "
          f"{sundays[0] if sundays else '-'}..{last_sat}, {len(plan)} query(ies)", flush=True)
    if args.dry_run:
        av.access_token()
        print("dry run: vendor token exchange OK; no queries submitted, nothing written")
        return 0
    if not sundays:
        print("  nothing to do: every week in range is already complete")
        return 0

    if conn is None:
        warehouse_db.init_db()
        conn = warehouse_db.connect()
        ensure_schema(conn)
    stamp = warehouse_db.now()
    try:
        result = run(conn, sundays, stamp)
    except Exception as exc:  # noqa: BLE001
        conn.close()
        warehouse_db.log_sync(PLATFORM, stamp, 0, "error", str(exc)[:500])
        print(f"FAILED: {exc}", file=sys.stderr)
        return 1
    conn.close()
    ok, miss = result["weeks_ok"], result["weeks_missing"]
    status = "ok" if ok and not miss else "degraded"
    msg = f"{len(ok)} week(s) complete"
    if ok:
        msg += f" {ok[0]}..{ok[-1]}"
    if miss:
        msg += f"; {len(miss)} missing (not published yet?): {', '.join(miss[:6])}"
    warehouse_db.log_sync(PLATFORM, stamp, result["rows"], status, msg)
    print(f"  [{status}] {msg}")
    if status == "ok":
        return 0
    # A missing recent week is a publication pause: resume next run.
    return 75 if ok or miss else 1


if __name__ == "__main__":
    raise SystemExit(main())
