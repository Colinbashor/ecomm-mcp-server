"""
Shopify order HISTORY backfill via the Bulk Operations API.

The daily connector (warehouse/connectors/shopify.py, `run_sync.py --only
shopify`) pages the regular GraphQL API, which is right for a few days and wrong
for years: a multi-year history is millions of rate-limited page requests, and
run_sync.py holds a whole window in memory before its first write. This script
instead submits ONE bulk query per calendar month, lets Shopify build the
result server-side, downloads a single JSONL file and upserts it.

SAME ROWS AS THE DAILY CONNECTOR, ON PURPOSE. Every row is built by the
connector's own helpers (`_order_rows`, `_discount_rows`, `_customer_row`,
`_tag_row`) from the same fields, so a backfilled month is indistinguishable
from one the daily sync wrote: `orders` (platform='shopify', one row per
order + SKU, `original_total`, `source`), plus the same side tables
(`shopify_order_discounts`, `shopify_order_tags` + `_coverage`, and
`shopify_order_customers` only when the app holds read_customers). A test pins
the bulk query's line-item fields to the connector's, so the two cannot drift.
One deliberate difference: bulk queries take no `first:` argument, so EVERY
line item is read, where the daily query stops at 50 per order.

A crawl restates each order in its month with its CURRENT status and tags, so
it doubles as a one-off status repair for old history (refunds and
cancellations that landed after the daily sync last saw an order).

BULK OPERATIONS MECHANICS (the parts that bite):
  * Only one bulk QUERY runs per app at a time on this API version. If one is
    already running (a killed earlier run, or shopify_customers_sync.py on the
    same app) the submit is refused; we wait for that op, then resubmit.
  * No pagination arguments anywhere in the query. The date filter goes in
    the top-level `orders(query:)` search string.
  * The JSONL puts each order on its own line and each line item on a
    SEPARATE line carrying `__parentId` = the order's gid, so the order node
    must select `id`. `discountAllocations` is a plain list, not a connection,
    so it stays inline on the line-item line. `customer` is a single object
    and is expected inline on the order line; a split-out Customer line is
    handled too, so a format change cannot silently drop every customer id.
  * currentBulkOperation is the app's MOST RECENT op, not necessarily ours, so
    polling falls back to node(id:) whenever the current op belongs to
    someone else.

RESUME, AND WHAT COUNTS AS DONE. `shopify_bulk_backfill_state` records every
window that was ASKED, with what it returned (including 0 orders) and the
fields version that crawled it, written only after that window's rows are
committed. A window is done when a recorded window covers it entirely, at the
current fields version or newer. So:
  * kill it at any point and re-run: finished months are skipped;
  * the current month, recorded only up to the day it ran, is re-crawled on a
    later run instead of being counted done;
  * bump BASE_FIELDS_VERSION when the query gains a field that history needs,
    and a PLAIN re-run re-crawls the older months, resumably. (`--redo`
    ignores state entirely and is rarely what you want.)
The version is derived from what this run can deliver, not hardcoded: the
customer id needs read_customers, and stamping months with the customer
version before the scope exists would mark them done without the ids. One
scope probe per run decides both the query and the stamp, so they agree.

READ_ALL_ORDERS. Without it the Admin API shows only the last 60 days, and an
older month comes back EMPTY rather than refused, which would record history
as "0 orders" and look like success. So before crawling, the token's scopes
are read from access_scopes.json; if that list is readable and lacks
read_all_orders, the run refuses any window older than 60 days. If the list
can't be read, the run warns and continues. (That the scope is listed there is
an assumption, not measured here; `--skip-scope-check` overrides a refusal you
know to be wrong.)

STATUS AND EXIT CODES (sync_log platform `shopify_bulk_backfill`):
  ok        windows crawled and at least one returned orders            exit 0
  degraded  paused on an upstream fault (5xx / transport errors outlasting
            retries, a bulk op that Shopify failed or that outran
            POLL_MAX_MIN), finished windows kept; or every window crawled
            came back empty                                              exit 75
  error     ours: bad credentials, ACCESS_DENIED, a GraphQL error, a
            cancelled op, a malformed export                             exit 1
A run with nothing left to crawl writes no sync_log row: it asked nothing.
This is a one-off job, so it is deliberately absent from warehouse_health.py's
cadence defaults.

Usage:
    python shopify_bulk_backfill.py --status                    # progress, no API calls
    python shopify_bulk_backfill.py --dry-run --months 1        # crawl + parse one month, write nothing
    python shopify_bulk_backfill.py                             # store's first order -> today, newest month first
    python shopify_bulk_backfill.py --start 2024-01-01 --end 2024-12-31
    python shopify_bulk_backfill.py --oldest-first --months 6   # cap this run at 6 months

Long-running on a big store (minutes per month, hours for years): run it
detached, not from a terminal session that might close.

Docs: https://shopify.dev/docs/api/usage/bulk-operations/queries
      https://shopify.dev/docs/api/admin-graphql/latest/queries/orders
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, timedelta

from dotenv import load_dotenv

from warehouse import db, net
from warehouse.connectors import shopify

PLATFORM = "shopify_bulk_backfill"
STATE_TABLE = "shopify_bulk_backfill_state"

POLL_SECONDS = 15            # bulk ops take seconds to minutes server-side
POLL_MAX_MIN = 120           # per window; past it, pause (the window is retried next run)
SUBMIT_ATTEMPTS = 5          # drain-and-resubmit cycles when another op holds the slot
THROTTLE_ATTEMPTS = 20       # GraphQL THROTTLED replies waited out per call
NO_ALL_ORDERS_DAYS = 60      # what the API shows without read_all_orders
EXIT_DEGRADED = 75

# Which set of fields a crawl delivers. BUMP BASE_FIELDS_VERSION (and keep
# CUSTOMER_FIELDS_VERSION above it) when the bulk query gains a field that
# history needs; a plain re-run then re-crawls every month recorded at an
# older version.
#   1 = orders (+ original_total, source), discount allocations, order tags
#   2 = 1 + customer id (shopify_order_customers): only with read_customers
BASE_FIELDS_VERSION = 1
CUSTOMER_FIELDS_VERSION = 2


def fields_version(include_customer: bool) -> int:
    return CUSTOMER_FIELDS_VERSION if include_customer else BASE_FIELDS_VERSION


class UpstreamPause(RuntimeError):
    """Shopify's side failed in a way the next run may get past. Finished
    windows are already saved, so the run logs `degraded` and exits 75."""


class BulkOpFailed(RuntimeError):
    """A bulk op ended FAILED / CANCELED / EXPIRED. Whether that is a pause or
    an error depends on whose op it was and why; see submit_bulk()."""

    def __init__(self, op_id: str, status: str | None, code: str | None) -> None:
        super().__init__(f"bulk op {op_id} {status}: {code}")
        self.status, self.code = status, code


# ---- windows ---------------------------------------------------------------

def _next_month(d: date) -> date:
    return date(d.year + (d.month == 12), 1 if d.month == 12 else d.month + 1, 1)


def month_windows(floor: date, ceil: date, oldest_first: bool = False) -> list[tuple[date, date]]:
    """Calendar-month (start, end) slices of [floor, ceil], both inclusive, so
    --start/--end are honoured to the day. Newest first unless asked."""
    out: list[tuple[date, date]] = []
    m = floor.replace(day=1)
    while m <= ceil:
        out.append((max(m, floor), min(_next_month(m) - timedelta(days=1), ceil)))
        m = _next_month(m)
    return out if oldest_first else out[::-1]


# ---- the bulk query --------------------------------------------------------

# Line-item fields: IDENTICAL to the daily connector's query (a test compares
# the two), because _order_rows/_discount_rows read exactly these.
_LINE_ITEM_FIELDS = (
    "sku title quantity "
    "discountedTotalSet { shopMoney { amount currencyCode } } "
    "originalTotalSet { shopMoney { amount } } "
    "discountAllocations { allocatedAmountSet { shopMoney { amount } } "
    "discountApplication { __typename allocationMethod targetSelection "
    "... on DiscountCodeApplication { code } "
    "... on AutomaticDiscountApplication { title } "
    "... on ManualDiscountApplication { title } "
    "... on ScriptDiscountApplication { title } } }"
)
# The connector's order fields plus `id`, which JSONL children point at.
_ORDER_FIELDS = "id name createdAt displayFinancialStatus sourceName tags"


def bulk_query_doc(start: str, end: str, include_customer: bool = False) -> str:
    """The bulk query for orders CREATED in [start, end] (UTC days, the same
    bounds as the connector's created pass). `customer { id }` only with
    read_customers: without it the whole submission fails ACCESS_DENIED.

    The search string is embedded with json.dumps rather than %-formatting the
    whole document, so its quotes are escaped and no stray %s can survive."""
    search = f"created_at:>='{start}T00:00:00Z' AND created_at:<='{end}T23:59:59Z'"
    customer = f" {shopify._CUSTOMER_FIELD}" if include_customer else ""
    return ("{ orders(query: %s) { edges { node { %s%s "
            "lineItems { edges { node { %s } } } } } } }"
            % (json.dumps(search), _ORDER_FIELDS, customer, _LINE_ITEM_FIELDS))


# ---- Admin GraphQL transport -----------------------------------------------

def _gql(query: str) -> dict:
    """One Admin GraphQL call. Transport errors and transient HTTP statuses are
    retried by net.request(); a THROTTLED reply (HTTP 200 with an error body)
    is waited out here. A transient status that outlasts net's retries is an
    upstream pause, anything else non-200 is an error."""
    shop = os.environ["SHOPIFY_SHOP"]
    url = f"https://{shop}/admin/api/{shopify.API_VERSION}/graphql.json"
    for _ in range(THROTTLE_ATTEMPTS):
        # Token resolved per call: a long backfill outlives the 24h token.
        headers = {"X-Shopify-Access-Token": shopify._access_token(shop),
                   "Content-Type": "application/json"}
        resp = net.request("POST", url, headers=headers, json={"query": query}, timeout=90)
        if resp.status_code in net.TRANSIENT_STATUS:
            raise UpstreamPause(f"Shopify API {resp.status_code} after retries")
        if resp.status_code != 200:
            raise RuntimeError(f"Shopify API {resp.status_code}: {resp.text[:300]}")
        payload = resp.json()
        errors = payload.get("errors") or []
        if any((e.get("extensions") or {}).get("code") == "THROTTLED" for e in errors):
            cost = (payload.get("extensions") or {}).get("cost") or {}
            rate = (cost.get("throttleStatus") or {}).get("restoreRate") or 50
            time.sleep(max(1.0, float(cost.get("requestedQueryCost") or 50) / float(rate)))
            continue
        if errors:
            raise RuntimeError(f"Shopify GraphQL error: {errors[:2]}")
        return payload["data"]
    raise UpstreamPause("Shopify kept throttling after retries")


_OP_FIELDS = "id status errorCode objectCount url"


def _current_bulk() -> dict | None:
    """The APP's most recent bulk query op, which may not be ours."""
    return _gql("{ currentBulkOperation(type: QUERY) { %s } }" % _OP_FIELDS)["currentBulkOperation"]


def _op_by_id(op_id: str) -> dict | None:
    """One bulk op by its own gid (BulkOperation implements Node)."""
    return _gql("{ node(id: %s) { ... on BulkOperation { %s } } }"
                % (json.dumps(op_id), _OP_FIELDS))["node"]


# Bulk op errorCodes that are Shopify's problem, not ours. ACCESS_DENIED (a
# missing scope) is ours and stays an error.
_UPSTREAM_ERROR_CODES = frozenset({"INTERNAL_SERVER_ERROR", "TIMEOUT"})


def _wait_for(op_id: str) -> dict:
    """Poll until OUR op finishes. If another job submitted after ours, the
    current op is theirs, and watching it alone would never see ours complete;
    so whenever the current op isn't ours, ask for ours by id."""
    for _ in range(int(POLL_MAX_MIN * 60 / POLL_SECONDS)):
        time.sleep(POLL_SECONDS)
        cur = _current_bulk()
        if not (cur and cur.get("id") == op_id):
            cur = _op_by_id(op_id)
        if not (cur and cur.get("id") == op_id):
            continue
        status = cur.get("status")
        if status == "COMPLETED":
            return cur
        if status in ("FAILED", "CANCELED", "EXPIRED"):
            raise BulkOpFailed(op_id, status, cur.get("errorCode"))
    raise UpstreamPause(f"bulk op {op_id} did not finish within {POLL_MAX_MIN} min")


def submit_bulk(doc: str) -> tuple[str | None, int]:
    """Run one bulk query to completion; return (jsonl_url, objectCount).
    The url is None when the query matched nothing."""
    mutation = ("mutation { bulkOperationRunQuery(query: %s) "
                "{ bulkOperation { id status } userErrors { field message } } }" % json.dumps(doc))
    for _ in range(SUBMIT_ATTEMPTS):
        data = _gql(mutation)["bulkOperationRunQuery"]
        errs = data.get("userErrors") or []
        if not errs:
            try:
                done = _wait_for(data["bulkOperation"]["id"])
            except BulkOpFailed as exc:
                if exc.status == "FAILED" and exc.code in _UPSTREAM_ERROR_CODES:
                    raise UpstreamPause(str(exc)) from exc
                raise   # ACCESS_DENIED, or a person cancelled it: look before re-running
            return done.get("url"), int(done.get("objectCount") or 0)
        msg = "; ".join(f"{e.get('field')}: {e.get('message')}" for e in errs)
        if "already in progress" not in msg.lower():
            raise RuntimeError(f"bulkOperationRunQuery userErrors: {msg}")
        # Another op holds the app's one bulk slot: let it finish, then retry.
        existing = _current_bulk()
        if existing and existing.get("status") in ("CREATED", "RUNNING", "CANCELING"):
            print(f"    another bulk op ({existing.get('id')}) is running; waiting for it",
                  flush=True)
            try:
                _wait_for(existing["id"])
            except BulkOpFailed:
                pass   # its failure is not ours, and the slot is free either way
        else:
            time.sleep(POLL_SECONDS)
    raise UpstreamPause("could not get the app's bulk query slot")


# ---- JSONL -> rows ---------------------------------------------------------

@dataclass
class Parsed:
    """One window's export, shaped exactly as the daily connector shapes it."""
    rows: list[dict] = field(default_factory=list)        # -> orders
    discounts: list[dict] = field(default_factory=list)   # -> shopify_order_discounts
    customers: list[dict] = field(default_factory=list)   # -> shopify_order_customers
    tags: list[dict] = field(default_factory=list)        # -> shopify_order_tags (+ coverage)
    orders: int = 0
    lines_read: int = 0


def parse_jsonl(lines: Iterable[str | bytes]) -> Parsed:
    """Regroup line-item lines under their order and build rows with the
    connector's own helpers. Pure: writes nothing."""
    orders: dict[str, dict] = {}
    items: dict[str, list[dict]] = {}
    customer_line: dict[str, str] = {}
    out = Parsed()
    for raw in lines:
        if not raw:
            continue
        out.lines_read += 1
        obj = json.loads(raw)
        parent = obj.get("__parentId")
        gid = str(obj.get("id") or "")
        if parent and gid.startswith("gid://shopify/Customer/"):
            customer_line[parent] = gid     # only if Shopify ever splits `customer` out
        elif parent:
            items.setdefault(parent, []).append(obj)
        elif gid.startswith("gid://shopify/Order/"):
            orders[gid] = obj
    orphans = (set(items) | set(customer_line)) - set(orders)
    if orphans:
        # A child whose order is missing means a damaged export; storing the
        # rest would silently drop those lines.
        raise RuntimeError(f"{len(orphans)} child line(s) reference orders absent "
                           f"from the export, e.g. {sorted(orphans)[0]}")

    for gid, o in orders.items():
        name = o.get("name")
        day = (o.get("createdAt") or "")[:10]
        lines_of = items.get(gid, [])
        out.rows.extend(shopify._order_rows(
            name, day, o.get("displayFinancialStatus"), lines_of, o.get("sourceName")))
        out.discounts.extend(shopify._discount_rows(name, day, lines_of))
        # Absent `customer` = not requested (no scope): record nothing.
        # Present but null = a guest checkout, which IS recorded.
        if "customer" in o or gid in customer_line:
            inline = (o.get("customer") or {}).get("id")
            out.customers.append(shopify._customer_row(
                name, day, {"id": inline or customer_line.get(gid)}))
        # Same rule as the connector: absent = not read; [] = read, untagged.
        if "tags" in o:
            out.tags.append(shopify._tag_row(name, day, o["tags"]))
    out.orders = len(orders)
    return out


def _download_once(url: str) -> Parsed:
    resp = net.request("GET", url, stream=True, timeout=300)
    try:
        if resp.status_code in net.TRANSIENT_STATUS:
            raise UpstreamPause(f"bulk result download HTTP {resp.status_code} after retries")
        resp.raise_for_status()
        return parse_jsonl(resp.iter_lines(decode_unicode=True))
    finally:
        resp.close()


def download_and_parse(url: str) -> Parsed:
    """The result url is a signed link valid for days and the parse writes
    nothing, so a stream that drops mid-file is simply fetched again."""
    return net.retry_call(_download_once, url, label="shopify bulk download")


def write_window(parsed: Parsed) -> None:
    """The same four writes the daily connector makes."""
    db.upsert_orders(parsed.rows)
    db.upsert_shopify_discounts(parsed.discounts)
    db.upsert_shopify_order_customers(parsed.customers)
    db.replace_shopify_order_tags(parsed.tags)


# ---- state -----------------------------------------------------------------

def ensure_state(conn) -> None:
    with conn:
        conn.execute(f"""
            CREATE TABLE IF NOT EXISTS {STATE_TABLE} (
                win_start      TEXT PRIMARY KEY,
                win_end        TEXT NOT NULL,
                orders         INTEGER NOT NULL,
                line_rows      INTEGER NOT NULL,
                object_count   INTEGER,
                fields_version INTEGER NOT NULL,
                done_at        TEXT NOT NULL
            )""")


def state_rows(conn) -> list[tuple[str, str, int]]:
    """(win_start, win_end, fields_version) per recorded window; [] when the
    table does not exist yet (a dry run never creates it)."""
    if conn is None or not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (STATE_TABLE,)).fetchone():
        return []
    return [(r[0], r[1], int(r[2])) for r in conn.execute(
        f"SELECT win_start, win_end, fields_version FROM {STATE_TABLE}")]


def is_done(window: tuple[date, date], recorded: list[tuple[str, str, int]], version: int) -> bool:
    """Covered entirely by one recorded window at `version` or newer. A window
    recorded only up to an earlier day (the month that was still running) does
    not cover the same month asked to a later end."""
    s, e = window[0].isoformat(), window[1].isoformat()
    return any(rs <= s and re_ >= e and rv >= version for rs, re_, rv in recorded)


def record_window(conn, window: tuple[date, date], parsed: Parsed,
                  object_count: int, version: int) -> None:
    with conn:   # named columns: AGENTS.md engineering rule 3
        conn.execute(
            f"INSERT OR REPLACE INTO {STATE_TABLE} "
            "(win_start, win_end, orders, line_rows, object_count, fields_version, done_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (window[0].isoformat(), window[1].isoformat(), parsed.orders, len(parsed.rows),
             object_count, version, db.now()))


# ---- pre-flight ------------------------------------------------------------

def granted_scopes() -> set[str] | None:
    """The token's scope handles, or None when they can't be read."""
    try:
        shop = os.environ["SHOPIFY_SHOP"]
        resp = net.request("GET", f"https://{shop}/admin/oauth/access_scopes.json",
                           headers={"X-Shopify-Access-Token": shopify._access_token(shop)},
                           timeout=30)
        if resp.status_code != 200:
            return None
        return {s.get("handle") for s in (resp.json().get("access_scopes") or [])}
    except Exception:   # noqa: BLE001 -- unknown is reported as unknown
        return None


def scope_problem(scopes: set[str] | None, start: date | None, today: date) -> str | None:
    """Why this run must not proceed, or None. `start` None means "auto-detect
    from the oldest order", which without read_all_orders would itself only
    see 60 days back and quietly shrink the backfill to match."""
    if scopes is None or "read_all_orders" in scopes:
        return None
    if start is not None and start >= today - timedelta(days=NO_ALL_ORDERS_DAYS):
        return None
    return ("the app's token lacks read_all_orders, so Shopify shows only the last "
            f"{NO_ALL_ORDERS_DAYS} days and older months would come back EMPTY, not refused. "
            "Add read_all_orders to the app, release a version and reinstall; or pass a "
            f"--start within the last {NO_ALL_ORDERS_DAYS} days; or --skip-scope-check if "
            "you know the scope is granted.")


def oldest_order_date() -> date | None:
    """UTC creation day of the store's first order (one cheap request)."""
    data = _gql("{ orders(first: 1, sortKey: CREATED_AT) { nodes { createdAt } } }")
    nodes = (data.get("orders") or {}).get("nodes") or []
    return date.fromisoformat(nodes[0]["createdAt"][:10]) if nodes else None


# ---- driver ----------------------------------------------------------------

@dataclass
class Tally:
    windows: int = 0
    orders: int = 0
    rows: int = 0
    empty: list[str] = field(default_factory=list)


def crawl(conn, todo: list[tuple[date, date]], include_customer: bool, version: int,
          dry_run: bool, tally: Tally) -> Parsed | None:
    """Crawl each window in turn; `tally` is updated as windows finish, so a
    caller that catches a pause still knows what was saved. Returns the first
    non-empty parse (for the dry-run sample)."""
    sample = None
    for window in todo:
        s, e = window[0].isoformat(), window[1].isoformat()
        t0 = time.time()
        url, object_count = submit_bulk(bulk_query_doc(s, e, include_customer))
        parsed = download_and_parse(url) if url else Parsed()
        if not dry_run:
            write_window(parsed)
            record_window(conn, window, parsed, object_count, version)   # only after the write
        tally.windows += 1
        tally.orders += parsed.orders
        tally.rows += len(parsed.rows)
        if not parsed.orders:
            tally.empty.append(s[:7])
        if sample is None and parsed.rows:
            sample = parsed
        print(f"  {s}..{e}  {parsed.orders:>8,} orders  {len(parsed.rows):>9,} lines  "
              f"{len(parsed.discounts):,} discounts  {len(parsed.customers):,} customer ids  "
              f"{len(parsed.tags):,} tag reads  (objectCount {object_count:,}, "
              f"{time.time() - t0:.0f}s)", flush=True)
    return sample


def print_status(conn, floor: date, ceil: date, version: int) -> None:
    """Progress without any API call. `version` is the offline estimate: the
    customer version shows only if SHOPIFY_CAPTURE_CUSTOMER says so."""
    windows = month_windows(floor, ceil, oldest_first=True)
    recorded = state_rows(conn)
    todo = [w for w in windows if not is_done(w, recorded, version)]
    stale = sum(1 for _, _, v in recorded if v < version)
    print(f"Shopify bulk backfill {floor} -> {ceil}  (fields_version {version}; no API calls made)")
    if version < CUSTOMER_FIELDS_VERSION:
        print("  NB read_customers is not probed here. If it has been granted, a real run "
              f"crawls at v{CUSTOMER_FIELDS_VERSION} and re-crawls every month below.")
    print(f"  months in range          : {len(windows)}")
    print(f"  done at this version     : {len(windows) - len(todo)}")
    print(f"  recorded at older version: {stale}")
    print(f"  REMAINING                : {len(todo)}")
    if todo:
        print(f"  remaining span           : {todo[0][0]:%Y-%m} .. {todo[-1][0]:%Y-%m}")
    o = conn.execute("SELECT COUNT(DISTINCT order_id), COUNT(*), MIN(order_date), MAX(order_date) "
                     "FROM orders WHERE platform='shopify'").fetchone()
    print(f"  orders table (shopify)   : {o[0]:,} orders, {o[1]:,} rows, {o[2]} .. {o[3]}")


def _parse_args(argv):
    ap = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--start", type=date.fromisoformat,
                    help="first day (YYYY-MM-DD); default: the store's first order")
    ap.add_argument("--end", type=date.fromisoformat, help="last day; default and cap: today")
    ap.add_argument("--oldest-first", action="store_true", help="default is newest month first")
    ap.add_argument("--months", type=int, help="crawl at most N months this run")
    ap.add_argument("--redo", action="store_true",
                    help="re-crawl every month, ignoring state (bumping BASE_FIELDS_VERSION "
                         "is the resumable way to re-crawl)")
    ap.add_argument("--dry-run", action="store_true",
                    help="submit, download and parse, but write nothing (not even sync_log)")
    ap.add_argument("--status", action="store_true", help="print progress; no API calls")
    ap.add_argument("--skip-scope-check", action="store_true",
                    help="proceed even if access_scopes.json does not list read_all_orders")
    return ap.parse_args(argv)


def main(argv=None) -> int:
    args = _parse_args(argv)
    load_dotenv()
    today = date.today()
    ceil = min(args.end or today, today)

    if args.status:
        db.init_db()
        conn = db.connect()
        try:
            ensure_state(conn)
            recorded = state_rows(conn)
            floor = args.start or (date.fromisoformat(min(r[0] for r in recorded))
                                   if recorded else None)
            if floor is None:
                print("Nothing recorded yet; pass --start to see the months a run would crawl.")
                return 0
            print_status(conn, floor, ceil, fields_version(bool(shopify._capture_override())))
        finally:
            conn.close()
        return 0

    if not os.environ.get("SHOPIFY_SHOP") or not (
            os.environ.get("SHOPIFY_CLIENT_SECRET") or os.environ.get("SHOPIFY_ADMIN_TOKEN")):
        print("SHOPIFY_SHOP plus SHOPIFY_CLIENT_ID/SHOPIFY_CLIENT_SECRET (or the legacy "
              "SHOPIFY_ADMIN_TOKEN) must be set in .env.", file=sys.stderr)
        return 1

    if not args.skip_scope_check:
        scopes = granted_scopes()
        if scopes is None:
            print("WARNING: could not read the token's scopes; if read_all_orders is missing, "
                  f"months older than {NO_ALL_ORDERS_DAYS} days will come back empty.", flush=True)
        problem = scope_problem(scopes, args.start, today)
        if problem:
            print(f"Refusing to run: {problem}", file=sys.stderr)
            return 1

    if args.dry_run:
        # Read state if it exists; create nothing.
        conn = db.connect_readonly() if db.DB_PATH.exists() else None
    else:
        db.init_db()
        conn = db.connect()
        ensure_state(conn)
    try:
        started = db.now()
        tally = Tally()
        try:
            floor = args.start or oldest_order_date()
            if floor is None:
                print("The store has no orders; nothing to backfill.")
                return 0
            if floor > ceil:
                print(f"--start {floor} is after --end {ceil}.", file=sys.stderr)
                return 1
            # ONE scope probe decides both what the query asks for and the
            # version months are stamped with, so a month can never be
            # recorded at the customer version without the field requested.
            include_customer = shopify.customer_capture_enabled()
            version = fields_version(include_customer)

            windows = month_windows(floor, ceil, oldest_first=args.oldest_first)
            recorded = [] if args.redo else state_rows(conn)
            pending = [w for w in windows if not is_done(w, recorded, version)]
            todo = pending[:args.months] if args.months else pending
            print(f"Shopify BULK backfill {floor} -> {ceil}: {len(windows)} months in range, "
                  f"{len(windows) - len(pending)} done, {len(todo)} to crawl this run"
                  f"{' [REDO]' if args.redo else ''}{' [DRY RUN]' if args.dry_run else ''}",
                  flush=True)
            print(f"  {'oldest' if args.oldest_first else 'newest'} first; fields_version "
                  f"{version} (customer ids "
                  f"{'ON' if include_customer else 'OFF: no read_customers scope'})", flush=True)
            if not todo:
                print("  nothing to do: every month in range is done at this version.")
                return 0
            sample = crawl(conn, todo, include_customer, version, args.dry_run, tally)
        except Exception as exc:  # noqa: BLE001 -- classified, logged, then re-raised or paused
            paused = isinstance(exc, UpstreamPause) or net.is_transient(exc)
            msg = (f"{'paused' if paused else 'failed'} after {tally.windows} month(s), "
                   f"{tally.orders} orders saved: {type(exc).__name__}: {exc}")
            print(f"\n{msg}", flush=True)
            if not args.dry_run:
                print("Finished months are saved; re-run to resume.", flush=True)
                db.log_sync(PLATFORM, started, tally.rows, "degraded" if paused else "error", msg)
            if paused:
                return EXIT_DEGRADED
            raise

        status = "ok" if tally.orders else "degraded"
        msg = (f"{floor}..{ceil}: {tally.windows} months, {tally.orders} orders, "
               f"{tally.rows} order+sku rows"
               + (f"; empty: {', '.join(tally.empty)}" if tally.empty else ""))
        print(f"\n=== {status.upper()}{' (dry run, nothing written)' if args.dry_run else ''} "
              f"=== {msg}", flush=True)
        if args.dry_run:
            for row in (sample.rows[:3] if sample else []):
                print("  sample row:", row)
            return 0
        db.log_sync(PLATFORM, started, tally.rows, status, msg)
        return 0 if status == "ok" else EXIT_DEGRADED
    finally:
        if conn is not None:
            conn.close()


if __name__ == "__main__":
    sys.exit(main())
