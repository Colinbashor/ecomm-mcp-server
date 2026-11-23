r"""
Postscript (SMS) -> warehouse sync.

Standalone script (not part of `run_sync.py`). It owns three tables, created
by `ensure_schema()`, so it is safe against a fresh `warehouse.db`.

What the Postscript public API v2 exposes: /subscribers, /keywords, /webhooks.
There are NO campaign, message, flow or revenue endpoints, so SMS campaign and
revenue performance is NOT available here. For attributed SMS revenue use your
email/SMS platform's own attribution (for example the Klaviyo connector's
attributed-revenue table, if you send SMS through it) or the Postscript
dashboard.

TABLES
  postscript_subscribers       one row per subscriber (PK ps_id, which holds the
                               v2 prefixed `id`, falling back to the legacy
                               `ps_id`). No email or phone number is stored,
                               only has_email / has_phone flags, sendable flags,
                               the Shopify customer id and a tag list.
  postscript_subscriber_daily  date | new_subscribers | new_promo_sendable |
                               new_with_shopify_customer, derived from created_at.
  postscript_keywords_daily    snapshot date | keyword_id | keyword |
                               triggered_count. triggered_count is CUMULATIVE:
                               the daily delta is the difference of consecutive
                               snapshots, and it can only be built from days a
                               run actually stored (no backfill exists).

CREDENTIALS
  POSTSCRIPT_SECRET_KEY   Bearer secret key (Postscript: Settings > API).
  Missing key -> clear SystemExit from check_required_env().

OPTIONAL
  POSTSCRIPT_MAX_PAGES    ignored-filter guard (default 2000 pages = 50,000
                          subscribers). See "Ignored filters" below.

API QUIRKS
  * Page size is fixed at 25; `limit` is ignored. A full pull of a large list is
    tens of thousands of requests, so nightly runs use a short `--days` window.
  * Filters that work: `created_at__gte` and `updated_at__gte` (ISO datetimes).
  * Ignored filters: any other spelling (created_at[gte], since, start_date...)
    is silently ignored and returns the FULL set. The first page's
    `page_info.total_pages` is checked against POSTSCRIPT_MAX_PAGES and the run
    refuses to continue past it. Pass `--allow-large` for a deliberate backfill.
  * Results are ordered by created_at ascending; pagination follows
    `next_cursor`. The loop stops on a missing cursor or an EMPTY page, never on
    a short page.
  * `subscriptions.promotional.can_send` false means opted out / not sendable.
  * A created_at window never sees opt-outs on older subscribers. `--with-updates`
    also pulls by updated_at to catch them, but it re-reads a lot of churn and
    is slow, so run it weekly rather than nightly.
  * Ids: v2 returns prefixed ids in `id`; `ps_id` is the legacy id. The table
    keys on whichever is present, so do not mix with rows keyed on legacy ids.

STATUS (sync_log)
  Each grain logs its own platform so one failing does not block the other:
  `postscript_keywords` and `postscript_subscribers`.
    ok        rows written
    degraded  the pull succeeded but returned nothing (an empty pull is never ok)
    error     the pull raised
  Exit code is 1 when any grain logged `error`, else 0.

USAGE
  python postscript_sync.py                      # last 7 days + keywords
  python postscript_sync.py --days 30
  python postscript_sync.py --since 2026-01-01 --allow-large   # backfill (slow)
  python postscript_sync.py --keywords-only
  python postscript_sync.py --with-updates       # weekly: also catch opt-outs
"""
from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime, timedelta, timezone

import requests
from dotenv import load_dotenv

from warehouse import db, net

load_dotenv()

BASE = "https://api.postscript.io/api/v2"
REQUIRED_ENV = ("POSTSCRIPT_SECRET_KEY",)
DEFAULT_MAX_PAGES = 2000
COMMIT_EVERY = 40  # pages

DDL = """
CREATE TABLE IF NOT EXISTS postscript_subscribers (
  ps_id TEXT PRIMARY KEY, created_at TEXT, updated_at TEXT,
  shopify_customer_id TEXT, has_email INTEGER, has_phone INTEGER,
  promo_can_send INTEGER, txn_can_send INTEGER, tags TEXT, synced_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_ps_sub_created ON postscript_subscribers(created_at);
CREATE TABLE IF NOT EXISTS postscript_subscriber_daily (
  date TEXT PRIMARY KEY, new_subscribers INTEGER, new_promo_sendable INTEGER,
  new_with_shopify_customer INTEGER, synced_at TEXT
);
CREATE TABLE IF NOT EXISTS postscript_keywords_daily (
  date TEXT, keyword_id TEXT, keyword TEXT, triggered_count INTEGER,
  created_at TEXT, synced_at TEXT,
  PRIMARY KEY (date, keyword_id)
);
"""


def ensure_schema(conn) -> None:
    """Create every table this script owns. Safe to repeat."""
    conn.executescript(DDL)
    conn.commit()


def check_required_env() -> None:
    """Fail fast and legibly when the key is missing."""
    missing = [v for v in REQUIRED_ENV if not os.environ.get(v, "").strip()]
    if missing:
        raise SystemExit(f"Missing required env var(s): {', '.join(missing)}. See .env.example.")


def max_pages() -> int:
    try:
        return int(os.environ.get("POSTSCRIPT_MAX_PAGES") or DEFAULT_MAX_PAGES)
    except ValueError:
        return DEFAULT_MAX_PAGES


def _session() -> requests.Session:
    s = requests.Session()
    s.headers.update({
        "Authorization": f"Bearer {os.environ['POSTSCRIPT_SECRET_KEY'].strip()}",
        "Accept": "application/json",
    })
    return s


def _get(session: requests.Session, path: str, params: dict | None = None) -> dict:
    resp = net.request("GET", f"{BASE}/{path}", session=session, params=params, timeout=60)
    resp.raise_for_status()
    return resp.json()


def _flag(v) -> int:
    return 1 if v else 0


def _row(sub: dict, stamp: str) -> tuple:
    subs = sub.get("subscriptions") or {}
    promo = (subs.get("promotional") or {}).get("can_send")
    txn = (subs.get("transactional") or {}).get("can_send")
    tags = sub.get("tags") or []
    if isinstance(tags, list):
        tags = ",".join(str(t.get("name", t) if isinstance(t, dict) else t) for t in tags)
    return (
        str(sub.get("id") or sub.get("ps_id")),
        sub.get("created_at"), sub.get("updated_at"),
        str(sub["shopify_customer_id"]) if sub.get("shopify_customer_id") else None,
        _flag(sub.get("email")), _flag(sub.get("phone_number")),
        _flag(promo), _flag(txn), tags or None, stamp,
    )


def pull_subscribers(session, conn, field: str, since_iso: str, *,
                     allow_large: bool = False, checked: dict | None = None) -> int:
    """Page through subscribers with `<field>__gte=since`; return rows upserted."""
    checked = checked if checked is not None else {}
    params = {f"{field}__gte": since_iso}
    stamp = db.now()
    n = pages = 0
    cursor = None
    while True:
        p = dict(params)
        if cursor:
            p["cursor"] = cursor
        data = _get(session, "subscribers", p)
        if not checked.get(field):
            # An ignored filter returns the whole list.
            total = (data.get("page_info") or {}).get("total_pages") or 0
            if total > max_pages() and not allow_large:
                raise RuntimeError(
                    f"{field}__gte filter looks ignored (total_pages={total} > "
                    f"{max_pages()}); refusing a full pull. Use --allow-large for a backfill.")
            checked[field] = True
        batch = data.get("subscribers") or []
        for sub in batch:
            conn.execute(
                """INSERT OR REPLACE INTO postscript_subscribers
                   (ps_id, created_at, updated_at, shopify_customer_id, has_email, has_phone,
                    promo_can_send, txn_can_send, tags, synced_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                _row(sub, stamp))
            n += 1
        pages += 1
        if pages % COMMIT_EVERY == 0:
            conn.commit()
            print(f"    {field}: {pages} pages, {n} rows ...", flush=True)
        cursor = data.get("next_cursor")
        if not cursor or not batch:
            break
    conn.commit()
    return n


def rebuild_daily(conn, since_date: str) -> int:
    stamp = db.now()
    conn.execute("DELETE FROM postscript_subscriber_daily WHERE date >= ?", (since_date,))
    cur = conn.execute(
        """INSERT INTO postscript_subscriber_daily
             (date, new_subscribers, new_promo_sendable, new_with_shopify_customer, synced_at)
           SELECT substr(created_at,1,10), COUNT(*), SUM(promo_can_send),
                  SUM(shopify_customer_id IS NOT NULL), ?
           FROM postscript_subscribers
           WHERE created_at IS NOT NULL AND substr(created_at,1,10) >= ?
           GROUP BY substr(created_at,1,10)""", (stamp, since_date))
    conn.commit()
    return cur.rowcount


def sync_keywords(session, conn) -> int:
    data = _get(session, "keywords")
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    stamp = db.now()
    n = 0
    for k in data.get("keywords") or []:
        conn.execute(
            """INSERT OR REPLACE INTO postscript_keywords_daily
               (date, keyword_id, keyword, triggered_count, created_at, synced_at)
               VALUES (?,?,?,?,?,?)""",
            (today, str(k.get("id")), k.get("keyword"), k.get("triggered_count"),
             k.get("created_at"), stamp))
        n += 1
    conn.commit()
    return n


def _status(rows: int) -> str:
    """An empty pull is `degraded`, never `ok`."""
    return "ok" if rows > 0 else "degraded"


def run(days: int, since: str | None, keywords_only: bool,
        with_updates: bool = False, allow_large: bool = False) -> int:
    """Run the sync; return the number of grains that logged `error`."""
    db.init_db()
    conn = db.connect()
    ensure_schema(conn)
    session = _session()
    errors = 0

    started = db.now()
    try:
        n = sync_keywords(session, conn)
        db.log_sync("postscript_keywords", started, n, _status(n),
                    "" if n else "keywords endpoint returned no rows")
        print(f"  - postscript_keywords     {_status(n).upper():9} {n} rows")
    except Exception as e:  # noqa: BLE001 - keywords failing must not block subscribers
        errors += 1
        db.log_sync("postscript_keywords", started, 0, "error", str(e))
        print(f"  - postscript_keywords     ERROR     {e}")

    if not keywords_only:
        start_dt = (datetime.fromisoformat(since) if since
                    else datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=days))
        since_iso = start_dt.strftime("%Y-%m-%dT00:00:00Z")
        started = db.now()
        try:
            checked: dict = {}
            n = pull_subscribers(session, conn, "created_at", since_iso,
                                 allow_large=allow_large, checked=checked)
            if with_updates:
                n += pull_subscribers(session, conn, "updated_at", since_iso,
                                      allow_large=allow_large, checked=checked)
            d = rebuild_daily(conn, since_iso[:10])
            db.log_sync("postscript_subscribers", started, n, _status(n),
                        "" if n else f"no subscribers returned since {since_iso[:10]}")
            print(f"  - postscript_subscribers  {_status(n).upper():9} {n} rows, {d} daily rows")
        except Exception as e:  # noqa: BLE001
            errors += 1
            db.log_sync("postscript_subscribers", started, 0, "error", str(e))
            print(f"  - postscript_subscribers  ERROR     {e}")
    conn.close()
    return errors


def main() -> None:
    p = argparse.ArgumentParser(description="Sync Postscript subscribers + keywords.")
    p.add_argument("--days", type=int, default=7, help="lookback days (default 7)")
    p.add_argument("--since", help="ISO date for a backfill (overrides --days; slow, 25 rows/page)")
    p.add_argument("--keywords-only", action="store_true")
    p.add_argument("--with-updates", action="store_true",
                   help="also re-pull by updated_at (catches opt-outs; slow, run weekly)")
    p.add_argument("--allow-large", action="store_true",
                   help="skip the ignored-filter page guard (deliberate backfill)")
    a = p.parse_args()
    check_required_env()
    sys.exit(1 if run(a.days, a.since, a.keywords_only, a.with_updates, a.allow_large) else 0)


if __name__ == "__main__":
    main()
