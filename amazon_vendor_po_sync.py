r"""
Amazon Vendor Central purchase orders -> warehouse (Vendor Orders API, READ-ONLY).

The POs are Amazon buying from the vendor: what Amazon ordered, at what wholesale cost,
for which fulfilment centre, and (from the status endpoint) how much the vendor
accepted and Amazon has received. This script never acknowledges or changes
a PO; it only calls GET endpoints.

Endpoints (Vendor Orders API v1, vendor token):
  GET /vendor/orders/v1/purchaseOrders               created / changed window, nextToken pages
  GET /vendor/orders/v1/purchaseOrders/{poNumber}    refresh one stored PO that is still open
  GET /vendor/orders/v1/purchaseOrdersStatus         accepted / received quantities per item

Tables:
  amazon_vendor_po              one row per PO (header + rolled-up units and net cost)
  amazon_vendor_po_items        one row per PO line, as ORDERED
  amazon_vendor_po_item_status  one row per PO line: acknowledgement + receiving
  amazon_vendor_po_coverage     every window asked for and how many POs came back

!! PO HISTORY IS NOT REBUILDABLE. On 2026-11-30 the API returned no PO dated
!! before 2026-06-17 for any window back to 2020 (about five months held).
!! Run this regularly and never delete these rows (AGENTS.md data rule 3).

Why three passes on a normal run (all verified 2026-11-30):
  * `createdAfter`/`createdBefore` gets new POs. It is NOT a filter on
    purchaseOrderDate: a PO dated 2026-06-17 came back for a window starting
    2026-11-01.
  * `changedAfter` only catches Amazon AMENDING a PO's contents (3 POs in ten
    days), not its state moving Acknowledged -> Closed. So every stored PO
    that is not Closed and fell outside the window is fetched again by number.
  * Status (`updatedAfter` + `createdAfter`) carries what Amazon received.

QUANTITIES MOVE. `amazon_vendor_po_items.ordered_quantity` (purchaseOrders)
is the CURRENT quantity: when Amazon cancels part of a line, typically as it
closes the PO, the ordered quantity drops and the original is gone from that
endpoint. The status endpoint keeps the history, stored as
original_ordered_quantity / ordered_quantity / cancelled_quantity. So accepted
can exceed "ordered" (about 6 % of lines on one account, 2026-11-30), and received can
differ from both. Ask which quantity a question means before summing.

Units: the POs seen so far are all `Eaches` (unitSize 1). `ordered_eaches` is
amount x unitSize when the unit is `Cases`; net cost is stored as given.

USAGE:
  python amazon_vendor_po_sync.py                    # created/changed/updated in the last 60 days + open POs
  python amazon_vendor_po_sync.py --dry-run          # plan + token check, no calls past that, no writes
  python amazon_vendor_po_sync.py --start 2026-01-01 # everything the API still holds
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from datetime import datetime, timedelta, timezone

from dotenv import load_dotenv

from warehouse import amazon_vendor as av
from warehouse import db as warehouse_db

load_dotenv()

PLATFORM = "amazon_vendor_po"
DEFAULT_DAYS = 60
PAGE_LIMIT = 100       # the API's maximum
MAX_PAGES = 500        # runaway guard: a nextToken that never ends is a bug, not data

DDL = """
CREATE TABLE IF NOT EXISTS amazon_vendor_po (
    purchase_order_number   TEXT PRIMARY KEY,
    purchase_order_state    TEXT,      -- New | Acknowledged | Closed
    purchase_order_type     TEXT,      -- RegularOrder | ConsignedOrder | NewProductIntroduction | RushOrder
    purchase_order_date     TEXT,      -- UTC ISO timestamp
    po_changed_date         TEXT,
    po_state_changed_date   TEXT,
    ship_window_start       TEXT,
    ship_window_end         TEXT,
    delivery_window_start   TEXT,
    delivery_window_end     TEXT,
    buying_party_id         TEXT,
    selling_party_id        TEXT,      -- your vendor code
    ship_to_party_id        TEXT,      -- Amazon fulfilment centre code
    bill_to_party_id        TEXT,
    payment_method          TEXT,
    deal_code               TEXT,
    item_count              INTEGER,
    ordered_eaches          INTEGER,
    ordered_net_cost        REAL,      -- SUM(ordered quantity x netCost)
    ordered_list_value      REAL,      -- SUM(ordered quantity x listPrice)
    currency                TEXT,
    first_seen_at           TEXT NOT NULL,
    synced_at               TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS amazon_vendor_po_items (
    purchase_order_number   TEXT NOT NULL,
    item_sequence_number    TEXT NOT NULL,
    asin                    TEXT,
    vendor_product_id       TEXT,
    ordered_quantity        INTEGER,
    unit_of_measure         TEXT,      -- Eaches | Cases
    unit_size               INTEGER,
    ordered_eaches          INTEGER,
    net_cost                REAL,      -- per unit, wholesale (what Amazon pays the vendor)
    list_price              REAL,
    currency                TEXT,
    back_order_allowed      INTEGER,
    synced_at               TEXT NOT NULL,
    PRIMARY KEY (purchase_order_number, item_sequence_number)
);
CREATE TABLE IF NOT EXISTS amazon_vendor_po_item_status (
    purchase_order_number   TEXT NOT NULL,
    item_sequence_number    TEXT NOT NULL,
    asin                    TEXT,
    po_status               TEXT,      -- OPEN | CLOSED (status endpoint's own vocabulary)
    po_last_updated         TEXT,
    ordered_quantity        INTEGER,   -- CURRENT, after Amazon's cancellations
    original_ordered_quantity INTEGER, -- first entry of orderedQuantityDetails
    cancelled_quantity      INTEGER,   -- original - current
    confirmation_status     TEXT,      -- ACCEPTED | PARTIALLY_ACCEPTED | REJECTED | UNCONFIRMED
    accepted_quantity       INTEGER,
    rejected_quantity       INTEGER,
    receive_status          TEXT,      -- NOT_RECEIVED | PARTIALLY_RECEIVED | RECEIVED
    received_quantity       INTEGER,
    last_receive_date       TEXT,
    synced_at               TEXT NOT NULL,
    PRIMARY KEY (purchase_order_number, item_sequence_number)
);
CREATE TABLE IF NOT EXISTS amazon_vendor_po_coverage (
    endpoint        TEXT NOT NULL,     -- purchaseOrders | purchaseOrdersStatus | purchaseOrder
    filter_kind     TEXT NOT NULL,     -- created | changed | updated | open_refresh
    window_start    TEXT NOT NULL,
    window_end      TEXT NOT NULL,
    orders_returned INTEGER NOT NULL,
    pages           INTEGER NOT NULL,
    synced_at       TEXT NOT NULL,
    PRIMARY KEY (endpoint, filter_kind, window_start, window_end)
);
"""


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Create the tables, then add any column a table created by an older
    version of this script lacks (ALTER appends, so INSERTs name columns)."""
    conn.executescript(DDL)
    for stmt in DDL.split(";"):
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

def _split_window(w: str | None) -> tuple[str | None, str | None]:
    if not w or "--" not in w:
        return None, None
    a, b = w.split("--", 1)
    return a or None, b or None


def _money(v) -> tuple[float | None, str | None]:
    if not isinstance(v, dict) or v.get("amount") in (None, ""):
        return None, None
    return float(v["amount"]), v.get("currencyCode")


def _qty(q) -> tuple[int | None, str | None, int | None, int | None]:
    """{amount, unitOfMeasure, unitSize} -> (amount, unit, size, eaches)."""
    if not isinstance(q, dict) or q.get("amount") is None:
        return None, None, None, None
    amount = int(q["amount"])
    unit = q.get("unitOfMeasure")
    size = int(q.get("unitSize") or 1)
    eaches = amount * size if (unit or "").lower() == "cases" else amount
    return amount, unit, size, eaches


def po_rows(order: dict, stamp: str) -> tuple[dict, list[dict]]:
    """One API order -> (header row, item rows)."""
    d = order.get("orderDetails") or {}
    items = []
    currencies = set()
    for it in d.get("items") or []:
        amount, unit, size, eaches = _qty(it.get("orderedQuantity"))
        net, c1 = _money(it.get("netCost"))
        lst, c2 = _money(it.get("listPrice"))
        currencies.update(c for c in (c1, c2) if c)
        items.append({
            "purchase_order_number": order["purchaseOrderNumber"],
            "item_sequence_number": str(it.get("itemSequenceNumber")),
            "asin": it.get("amazonProductIdentifier"),
            "vendor_product_id": it.get("vendorProductIdentifier"),
            "ordered_quantity": amount, "unit_of_measure": unit, "unit_size": size,
            "ordered_eaches": eaches, "net_cost": net, "list_price": lst,
            "currency": c1 or c2,
            "back_order_allowed": None if it.get("isBackOrderAllowed") is None
            else int(bool(it.get("isBackOrderAllowed"))),
            "synced_at": stamp,
        })
    if len(currencies) > 1:
        raise ValueError(f"PO {order['purchaseOrderNumber']}: mixed currencies {sorted(currencies)}")

    def line_value(row: dict, col: str) -> float:
        # net cost is per ordered unit of measure, so multiply by the ordered
        # quantity, not by eaches
        return (row["ordered_quantity"] or 0) * (row[col] or 0)

    ship_s, ship_e = _split_window(d.get("shipWindow"))
    del_s, del_e = _split_window(d.get("deliveryWindow"))
    header = {
        "purchase_order_number": order["purchaseOrderNumber"],
        "purchase_order_state": order.get("purchaseOrderState"),
        "purchase_order_type": d.get("purchaseOrderType"),
        "purchase_order_date": d.get("purchaseOrderDate"),
        "po_changed_date": d.get("purchaseOrderChangedDate"),
        "po_state_changed_date": d.get("purchaseOrderStateChangedDate"),
        "ship_window_start": ship_s, "ship_window_end": ship_e,
        "delivery_window_start": del_s, "delivery_window_end": del_e,
        "buying_party_id": (d.get("buyingParty") or {}).get("partyId"),
        "selling_party_id": (d.get("sellingParty") or {}).get("partyId"),
        "ship_to_party_id": (d.get("shipToParty") or {}).get("partyId"),
        "bill_to_party_id": (d.get("billToParty") or {}).get("partyId"),
        "payment_method": d.get("paymentMethod"),
        "deal_code": d.get("dealCode"),
        "item_count": len(items),
        "ordered_eaches": sum(r["ordered_eaches"] or 0 for r in items),
        "ordered_net_cost": round(sum(line_value(r, "net_cost") for r in items), 2),
        "ordered_list_value": round(sum(line_value(r, "list_price") for r in items), 2),
        "currency": currencies.pop() if currencies else None,
        "synced_at": stamp,
    }
    return header, items


def status_rows(status: dict, stamp: str) -> list[dict]:
    out = []
    for it in status.get("itemStatus") or []:
        ack = it.get("acknowledgementStatus") or {}
        details = ack.get("acknowledgementStatusDetails") or []
        accepted = (ack.get("acceptedQuantity") or {}).get("amount")
        if accepted is None and details:
            accepted = sum((x.get("acceptedQuantity") or {}).get("amount") or 0 for x in details)
        rejected = (ack.get("rejectedQuantity") or {}).get("amount")
        if rejected is None and details:
            rejected = sum((x.get("rejectedQuantity") or {}).get("amount") or 0 for x in details)
        rcv = it.get("receivingStatus") or {}
        oq = it.get("orderedQuantity") or {}
        current = (oq.get("orderedQuantity") or {}).get("amount")
        history = oq.get("orderedQuantityDetails") or []
        original = ((history[0].get("orderedQuantity") or {}).get("amount")
                    if history else current)
        out.append({
            "purchase_order_number": status["purchaseOrderNumber"],
            "item_sequence_number": str(it.get("itemSequenceNumber")),
            "asin": it.get("buyerProductIdentifier"),
            "po_status": status.get("purchaseOrderStatus"),
            "po_last_updated": status.get("lastUpdatedDate"),
            "ordered_quantity": current, "original_ordered_quantity": original,
            "cancelled_quantity": (original - current
                                   if original is not None and current is not None else None),
            "confirmation_status": ack.get("confirmationStatus"),
            "accepted_quantity": accepted, "rejected_quantity": rejected,
            "receive_status": rcv.get("receiveStatus"),
            "received_quantity": (rcv.get("receivedQuantity") or {}).get("amount"),
            "last_receive_date": rcv.get("lastReceiveDate"),
            "synced_at": stamp,
        })
    return out


# ---- writes ---------------------------------------------------------------------

def _upsert(conn: sqlite3.Connection, table: str, rows: list[dict]) -> None:
    if not rows:
        return
    cols = list(rows[0].keys())
    conn.executemany(
        f"INSERT OR REPLACE INTO {table} ({', '.join(cols)}) "
        f"VALUES ({', '.join('?' for _ in cols)})",
        [tuple(r[c] for c in cols) for r in rows])


def store_orders(conn: sqlite3.Connection, orders: list[dict], stamp: str) -> int:
    """Upsert POs; a PO's item set is replaced wholesale (an amended PO can
    drop a line). first_seen_at survives the replace."""
    n = 0
    with conn:
        for o in orders:
            header, items = po_rows(o, stamp)
            prior = conn.execute(
                "SELECT first_seen_at FROM amazon_vendor_po WHERE purchase_order_number=?",
                (header["purchase_order_number"],)).fetchone()
            header["first_seen_at"] = prior[0] if prior else stamp
            _upsert(conn, "amazon_vendor_po", [header])
            conn.execute("DELETE FROM amazon_vendor_po_items WHERE purchase_order_number=?",
                         (header["purchase_order_number"],))
            _upsert(conn, "amazon_vendor_po_items", items)
            n += 1 + len(items)
    return n


def store_statuses(conn: sqlite3.Connection, statuses: list[dict], stamp: str) -> int:
    rows = [r for s in statuses for r in status_rows(s, stamp)]
    with conn:
        _upsert(conn, "amazon_vendor_po_item_status", rows)
    return len(rows)


def record_coverage(conn: sqlite3.Connection, endpoint: str, kind: str, start: str,
                    end: str, returned: int, pages: int, stamp: str) -> None:
    with conn:
        conn.execute(
            """INSERT OR REPLACE INTO amazon_vendor_po_coverage
               (endpoint, filter_kind, window_start, window_end, orders_returned, pages, synced_at)
               VALUES (?,?,?,?,?,?,?)""", (endpoint, kind, start, end, returned, pages, stamp))


# ---- API ------------------------------------------------------------------------

def fetch_all(path: str, list_key: str, params: dict, get=None) -> tuple[list[dict], int]:
    """Follow nextToken to the end. Raises past MAX_PAGES rather than storing
    a truncated set (AGENTS.md engineering rule 7)."""
    get = get or av.get_json
    out: list[dict] = []
    token = None
    for page in range(1, MAX_PAGES + 1):
        q = dict(params, limit=PAGE_LIMIT)
        if token:
            q["nextToken"] = token
        payload = (get(path, q) or {}).get("payload") or {}
        out += payload.get(list_key) or []
        token = (payload.get("pagination") or {}).get("nextToken")
        if not token:
            return out, page
    raise RuntimeError(f"{path}: still paging after {MAX_PAGES} pages")


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def open_po_numbers(conn: sqlite3.Connection, exclude: set[str]) -> list[str]:
    rows = conn.execute(
        "SELECT purchase_order_number FROM amazon_vendor_po "
        "WHERE COALESCE(purchase_order_state, '') <> 'Closed'").fetchall()
    return sorted(r[0] for r in rows if r[0] not in exclude)


def run(conn: sqlite3.Connection, start: datetime, end: datetime, stamp: str,
        get=None) -> dict:
    get = get or av.get_json
    s, e = _iso(start), _iso(end)
    out = {"orders": 0, "rows": 0, "statuses": 0, "refreshed": 0}
    seen: set[str] = set()
    for kind, params in (("created", {"createdAfter": s, "createdBefore": e,
                                      "includeDetails": "true", "sortOrder": "ASC"}),
                         ("changed", {"changedAfter": s, "changedBefore": e,
                                      "includeDetails": "true", "sortOrder": "ASC"})):
        orders, pages = fetch_all("/vendor/orders/v1/purchaseOrders", "orders", params, get)
        orders = [o for o in orders if o.get("purchaseOrderNumber") not in seen]
        seen.update(o["purchaseOrderNumber"] for o in orders)
        out["rows"] += store_orders(conn, orders, stamp)
        out["orders"] += len(orders)
        record_coverage(conn, "purchaseOrders", kind, s, e, len(orders), pages, stamp)
        print(f"    purchaseOrders {kind} {s}..{e}: {len(orders)} new to this run, "
              f"{pages} page(s)", flush=True)

    # State changes are invisible to both filters: refetch every stored PO
    # that is not Closed and was not in this run's windows.
    stale = open_po_numbers(conn, seen)
    refreshed = []
    for po in stale:
        body = get(f"/vendor/orders/v1/purchaseOrders/{po}", None) or {}
        order = body.get("payload")
        if order and order.get("purchaseOrderNumber"):
            refreshed.append(order)
    out["rows"] += store_orders(conn, refreshed, stamp)
    out["refreshed"] = len(refreshed)
    record_coverage(conn, "purchaseOrder", "open_refresh", s, e, len(refreshed), len(stale), stamp)
    if stale:
        print(f"    refreshed {len(refreshed)}/{len(stale)} open PO(s) outside the window",
              flush=True)

    statuses: dict[str, dict] = {}
    for kind, params in (("created", {"createdAfter": s, "createdBefore": e}),
                         ("updated", {"updatedAfter": s, "updatedBefore": e})):
        got, pages = fetch_all("/vendor/orders/v1/purchaseOrdersStatus", "ordersStatus",
                               params, get)
        for st in got:
            statuses[st["purchaseOrderNumber"]] = st
        record_coverage(conn, "purchaseOrdersStatus", kind, s, e, len(got), pages, stamp)
        print(f"    purchaseOrdersStatus {kind}: {len(got)} PO(s), {pages} page(s)", flush=True)
    out["statuses"] = store_statuses(conn, list(statuses.values()), stamp)
    out["rows"] += out["statuses"]
    return out


def run_status(result: dict) -> str:
    """ok when any PO came back. A window with zero POs is `degraded`: an
    active vendor receives POs weekly, so an empty 60-day answer is far likelier a broken
    pull (or a window past the ~5-month floor) than a real quiet spell."""
    return "ok" if (result["orders"] or result["refreshed"]) else "degraded"


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--days", type=int, default=DEFAULT_DAYS,
                   help=f"window length ending now (default {DEFAULT_DAYS}); ignored with --start")
    p.add_argument("--start", help="window start YYYY-MM-DD (UTC midnight)")
    p.add_argument("--end", help="window end YYYY-MM-DD (exclusive; default now)")
    p.add_argument("--dry-run", action="store_true",
                   help="print the window and check the vendor token; no PO calls, no writes")
    args = p.parse_args(argv)

    now = datetime.now(timezone.utc).replace(microsecond=0)
    end = (datetime.fromisoformat(args.end).replace(tzinfo=timezone.utc)
           if args.end else now)
    start = (datetime.fromisoformat(args.start).replace(tzinfo=timezone.utc)
             if args.start else end - timedelta(days=args.days))
    if start >= end:
        p.error(f"empty window {start}..{end}")

    missing = av.missing_env()
    if missing:
        print(f"amazon_vendor_po_sync: missing env var(s) {', '.join(missing)}; skipping. "
              "See docs/amazon-vendor.md#setup.", file=sys.stderr)
        return 1

    print(f"Amazon vendor POs: created/changed/updated {_iso(start)}..{_iso(end)} "
          "+ refresh of stored open POs", flush=True)
    if args.dry_run:
        av.access_token()
        print("dry run: vendor token exchange OK; no PO calls made, nothing written")
        return 0

    warehouse_db.init_db()
    conn = warehouse_db.connect()
    ensure_schema(conn)
    stamp = warehouse_db.now()
    try:
        result = run(conn, start, end, stamp)
    except Exception as exc:  # noqa: BLE001
        conn.close()
        warehouse_db.log_sync(PLATFORM, stamp, 0, "error", str(exc)[:500])
        print(f"FAILED: {exc}", file=sys.stderr)
        return 1
    status = run_status(result)
    totals = conn.execute(
        "SELECT COUNT(*), SUM(ordered_eaches), SUM(ordered_net_cost) FROM amazon_vendor_po "
        "WHERE purchase_order_date >= ? AND purchase_order_date < ?",
        (_iso(start), _iso(end))).fetchone()
    conn.close()
    msg = (f"{_iso(start)[:10]}..{_iso(end)[:10]}: {result['orders']} POs, "
           f"{result['refreshed']} open POs refreshed, {result['statuses']} item statuses")
    warehouse_db.log_sync(PLATFORM, stamp, result["rows"], status, msg)
    print(f"  [{status}] {msg}")
    print(f"  POs dated in the window: {totals[0]}, {totals[1] or 0:,} eaches, "
          f"net cost ${totals[2] or 0:,.2f}")
    return 0 if status == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
