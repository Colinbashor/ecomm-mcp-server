r"""
Amazon Ads change history (POST /history) -> warehouse.  READ-ONLY.

Every bid, budget, placement-adjustment and status change made on the account,
by anyone or anything (Amazon's History API does not say who), for the last
90 days. History older than 90 days is gone for good, so this runs nightly and
keeps what it has seen:

  amazon_ads_history_events   — one row per change event, deduplicated on
                                (account_id, timestamp_ms, entity_type,
                                entity_id, change_type, previous_value,
                                new_value). Never deleted.
  amazon_ads_history_coverage — one row per (time slice, event type, campaign
                                batch) actually requested: what was asked for,
                                Amazon's totalRecords, and how many events
                                came back. Read this, never the absence of
                                events, to know whether a window was pulled.

How the API behaves (verified live 2026-12-21, docs/amazon-ads.md):
  * Floor: fromDate older than exactly 90 days is a 400.
  * `count` must be 50..200. `pageOffset` is a PAGE number (0, 1, 2...), not a
    record offset; the response gives `maxPageNumber` and `totalRecords`.
  * An unscoped query ({"CAMPAIGN": {}}) returns nothing. CAMPAIGN events need
    `eventTypeIds` (campaign ids, several per request work); child events need
    `parents: [{"campaignId": ...}]`.
  * A KEYWORD query with campaign parents returns that campaign's
    PRODUCT_TARGETING events too, and vice versa. Both are queried (cheaply,
    see fetch_type) and the primary key drops the duplicates.
  * A query is capped at 10,000 records, so a slice whose totalRecords is over
    the cap is split in half by time until it fits.
  * The endpoint throttles hard (429 after a handful of calls); requests are
    paced and 429s backed off.

USAGE:
  python amazon_ads_history_sync.py --probe            # token + one request; writes nothing
  python amazon_ads_history_sync.py                    # last 3 days (nightly)
  python amazon_ads_history_sync.py --days 89          # backfill to the floor
  python amazon_ads_history_sync.py --days 89 --resume # skip slices coverage says are complete
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

from warehouse import db as warehouse_db
from warehouse import net
from warehouse.connectors.amazon_ads import REGION_HOSTS, _access_token

load_dotenv()
DB = Path(os.environ.get("WAREHOUSE_DB", Path(__file__).resolve().parent / "warehouse.db"))

PLATFORM = "amazon_ads_history"
REQUIRED_ENV = ("AMAZON_ADS_CLIENT_ID", "AMAZON_ADS_CLIENT_SECRET",
                "AMAZON_ADS_REFRESH_TOKEN", "AMAZON_ADS_PROFILE_ID")
# The profile's timezone (GET /v2/profiles, `timezone`): US profiles are
# America/Los_Angeles. Set AMAZON_ADS_TIMEZONE for another marketplace.
PROFILE_TZ = ZoneInfo(os.environ.get("AMAZON_ADS_TIMEZONE") or "America/Los_Angeles")
DAY_MS = 86_400_000
FLOOR_DAYS = 90
RECORD_CAP = 10_000
PAGE = 200
BATCH = 10              # campaigns per request: Amazon allows at most 10 ids (400 above that, 2026-12-21)
SLICE_DAYS = 7
# Child event types queried with campaign parents. CAMPAIGN is queried by id.
CHILD_TYPES = ("KEYWORD", "PRODUCT_TARGETING", "AD_GROUP", "NEGATIVE_KEYWORD",
               "NEGATIVE_PRODUCT_TARGETING", "AD")

DDL = """
CREATE TABLE IF NOT EXISTS amazon_ads_history_events (
    account_id      TEXT NOT NULL,
    timestamp_ms    INTEGER NOT NULL,
    entity_type     TEXT NOT NULL,
    entity_id       TEXT NOT NULL,
    change_type     TEXT NOT NULL,
    previous_value  TEXT NOT NULL DEFAULT '',
    new_value       TEXT NOT NULL DEFAULT '',
    event_at_utc    TEXT NOT NULL,
    event_date      TEXT NOT NULL,     -- profile-local (Pacific) date, matches report dates
    event_hour      INTEGER,           -- profile-local hour 0-23
    campaign_id     TEXT,
    ad_group_id     TEXT,
    metadata_json   TEXT,
    synced_at       TEXT NOT NULL,
    PRIMARY KEY (account_id, timestamp_ms, entity_type, entity_id, change_type,
                 previous_value, new_value)
);
CREATE INDEX IF NOT EXISTS idx_azhist_date ON amazon_ads_history_events(event_date);
CREATE INDEX IF NOT EXISTS idx_azhist_campaign ON amazon_ads_history_events(campaign_id);
CREATE INDEX IF NOT EXISTS idx_azhist_entity ON amazon_ads_history_events(entity_id);

CREATE TABLE IF NOT EXISTS amazon_ads_history_coverage (
    account_id      TEXT NOT NULL,
    from_ms         INTEGER NOT NULL,
    to_ms           INTEGER NOT NULL,
    event_type      TEXT NOT NULL,
    batch_key       TEXT NOT NULL,     -- sha1 of the sorted campaign ids
    campaign_ids    TEXT NOT NULL,     -- JSON list
    total_records   INTEGER,           -- Amazon's totalRecords for the query
    events_returned INTEGER,
    status          TEXT NOT NULL,     -- complete | duplicate_of_keyword | error
    message         TEXT,
    fetched_at      TEXT NOT NULL,
    PRIMARY KEY (account_id, from_ms, to_ms, event_type, batch_key)
);
"""

INSERT_EVENT = """INSERT OR IGNORE INTO amazon_ads_history_events
    (account_id, timestamp_ms, entity_type, entity_id, change_type, previous_value,
     new_value, event_at_utc, event_date, event_hour, campaign_id, ad_group_id,
     metadata_json, synced_at)
    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)"""

INSERT_COVERAGE = """INSERT OR REPLACE INTO amazon_ads_history_coverage
    (account_id, from_ms, to_ms, event_type, batch_key, campaign_ids, total_records,
     events_returned, status, message, fetched_at)
    VALUES (?,?,?,?,?,?,?,?,?,?,?)"""


def _s(v) -> str:
    return "" if v is None else str(v)


def event_row(e: dict, acct: str, stamp: str) -> tuple:
    ts = int(e["timestamp"])
    utc = datetime.fromtimestamp(ts / 1000, tz=timezone.utc)
    local = utc.astimezone(PROFILE_TZ)
    meta = e.get("metadata") or {}
    camp = meta.get("campaignId")
    if camp is None and e.get("entityType") == "CAMPAIGN":
        camp = e.get("entityId")
    return (acct, ts, _s(e.get("entityType")), _s(e.get("entityId")), _s(e.get("changeType")),
            _s(e.get("previousValue")), _s(e.get("newValue")),
            utc.isoformat(timespec="seconds"), local.date().isoformat(), local.hour,
            _s(camp) or None, _s(meta.get("adGroupId")) or None,
            json.dumps(meta, sort_keys=True) if meta else None, stamp)


def batch_key(ids: list[str]) -> str:
    return hashlib.sha1(",".join(sorted(ids)).encode()).hexdigest()[:16]


def event_types_body(event_type: str, ids: list[str]) -> dict:
    if event_type == "CAMPAIGN":
        return {"CAMPAIGN": {"eventTypeIds": ids}}
    return {event_type: {"parents": [{"campaignId": i} for i in ids]}}


def slices(from_ms: int, to_ms: int, days: int = SLICE_DAYS) -> list[tuple[int, int]]:
    out, lo = [], from_ms
    while lo < to_ms:
        hi = min(to_ms, lo + days * DAY_MS)
        out.append((lo, hi))
        lo = hi
    return out


class HistoryClient:
    """Thin read-only client. `post` is injectable for tests."""

    def __init__(self, host: str, headers: dict, post=None, sleep=time.sleep, pace: float = 1.0):
        self.host, self.headers, self.sleep, self.pace = host, headers, sleep, pace
        self._post = post or (lambda url, h, body: net.request("POST", url, headers=h, json=body, timeout=60))

    def page(self, from_ms: int, to_ms: int, etypes: dict, page_no: int) -> dict:
        body = {"fromDate": from_ms, "toDate": to_ms, "eventTypes": etypes, "count": PAGE,
                "pageOffset": page_no, "sort": {"key": "DATE", "direction": "ASC"}}
        for attempt in range(10):
            self.sleep(self.pace)
            r = self._post(f"{self.host}/history", self.headers, body)
            if r.status_code == 401:
                self.headers["Authorization"] = f"Bearer {_access_token()}"
                continue
            if r.status_code == 429 or r.status_code >= 500:
                # net.request already retried a few times; the bucket refills slowly.
                self.sleep(min(120, 15 * (attempt + 1)))
                continue
            if r.status_code != 200:
                raise RuntimeError(f"history {r.status_code}: {r.text[:200]}")
            return r.json()
        raise RuntimeError("history: still throttled after 10 attempts")


def fetch_type(client: HistoryClient, from_ms: int, to_ms: int, event_type: str,
               ids: list[str], keyword_total: int | None = None) -> tuple[list[dict], int, str]:
    """All events of one type for one campaign batch in [from_ms, to_ms).
    Splits the window in half while Amazon's totalRecords is over the cap.
    For PRODUCT_TARGETING, when page 0's total equals the KEYWORD query's total
    for the same batch and window, the rest is the same set (verified
    2026-12-21) and is skipped: status duplicate_of_keyword."""
    etypes = event_types_body(event_type, ids)
    first = client.page(from_ms, to_ms, etypes, 0)
    total = int(first.get("totalRecords") or 0)
    if total > RECORD_CAP and to_ms - from_ms > 60_000:
        mid = (from_ms + to_ms) // 2
        a, ta, _ = fetch_type(client, from_ms, mid, event_type, ids)
        b, tb, _ = fetch_type(client, mid, to_ms, event_type, ids)
        return a + b, ta + tb, "complete"
    events = list(first.get("events") or [])
    if event_type == "PRODUCT_TARGETING" and keyword_total is not None and total == keyword_total:
        return events, total, "duplicate_of_keyword"
    pages = int(first.get("maxPageNumber") or 0)
    for p in range(1, pages):
        events += client.page(from_ms, to_ms, etypes, p).get("events") or []
    return events, total, "complete"


def campaign_ids(conn: sqlite3.Connection, since: str) -> list[str]:
    """Campaigns worth asking about: any with spend in ad_metrics since `since`,
    plus any ENABLED in the latest SP settings snapshot. Paused and archived campaigns with
    no recent spend cannot have recent bid changes worth paying throttle for."""
    ids = {r[0] for r in conn.execute(
        "SELECT DISTINCT campaign_id FROM ad_metrics WHERE platform='amazon' AND date >= ? AND spend > 0",
        (since,))}
    try:
        ids |= {r[0] for r in conn.execute(
            """SELECT campaign_id FROM amazon_ad_placement_settings
               WHERE state = 'ENABLED'
                 AND snapshot_date = (SELECT MAX(snapshot_date) FROM amazon_ad_placement_settings)""")}
    except sqlite3.OperationalError:
        pass  # table not created yet on a fresh database
    return sorted(i for i in ids if i)


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(DDL)
    conn.commit()


def done_slices(conn, acct: str) -> set[tuple]:
    return {tuple(r) for r in conn.execute(
        "SELECT from_ms, to_ms, event_type, batch_key FROM amazon_ads_history_coverage "
        "WHERE account_id=? AND status IN ('complete','duplicate_of_keyword')", (acct,))}


def run(conn: sqlite3.Connection, client: HistoryClient, acct: str, from_ms: int, to_ms: int,
        ids: list[str], resume: bool = False, stamp: str | None = None) -> tuple[int, int, list[str]]:
    """Returns (events_seen, new_rows, failures)."""
    stamp = stamp or datetime.now(timezone.utc).isoformat(timespec="seconds")
    done = done_slices(conn, acct) if resume else set()
    seen = new = 0
    failures: list[str] = []
    batches = [ids[i:i + BATCH] for i in range(0, len(ids), BATCH)]
    for lo, hi in slices(from_ms, to_ms):
        for b in batches:
            bk = batch_key(b)
            kw_total = None
            for et in ("CAMPAIGN", *CHILD_TYPES):
                if (lo, hi, et, bk) in done:
                    continue
                try:
                    evs, total, status = fetch_type(client, lo, hi, et, b,
                                                    kw_total if et == "PRODUCT_TARGETING" else None)
                except Exception as e:  # noqa: BLE001 — one slice must not end the run
                    failures.append(f"{et} {lo}: {str(e)[:120]}")
                    with conn:
                        conn.execute(INSERT_COVERAGE, (acct, lo, hi, et, bk, json.dumps(b), None, 0,
                                                       "error", str(e)[:300], stamp))
                    continue
                if et == "KEYWORD":
                    kw_total = total
                before = conn.total_changes
                with conn:
                    conn.executemany(INSERT_EVENT, [event_row(e, acct, stamp) for e in evs])
                    new_here = conn.total_changes - before
                    conn.execute(INSERT_COVERAGE, (acct, lo, hi, et, bk, json.dumps(b), total,
                                                   len(evs), status, None, stamp))
                seen += len(evs)
                new += new_here
                day = datetime.fromtimestamp(lo / 1000, tz=timezone.utc).date()
                print(f"    {day} {et:27s} batch {bk[:6]}: {len(evs)} events ({new_here} new)", flush=True)
    return seen, new, failures


def _headers(acct: str) -> dict:
    return {"Authorization": f"Bearer {_access_token()}",
            "Amazon-Advertising-API-ClientId": os.environ["AMAZON_ADS_CLIENT_ID"],
            "Amazon-Advertising-API-Scope": acct, "Content-Type": "application/json"}


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--days", type=int, default=3, help="window ending now (max 89; default 3)")
    p.add_argument("--resume", action="store_true", help="skip slices coverage records as complete")
    p.add_argument("--probe", action="store_true", help="token + one request; writes nothing")
    args = p.parse_args(argv)
    missing = [k for k in REQUIRED_ENV if not os.environ.get(k)]
    if missing:
        print(f"amazon_ads_history_sync: missing env var(s): {', '.join(missing)}", file=sys.stderr)
        return 1
    days = min(args.days, FLOOR_DAYS - 1)  # a day of margin: the floor moves while we run
    acct = os.environ["AMAZON_ADS_PROFILE_ID"]
    host = REGION_HOSTS[os.environ.get("AMAZON_ADS_REGION", "NA")]
    to_ms = int(time.time() * 1000)
    from_ms = to_ms - days * DAY_MS
    client = HistoryClient(host, _headers(acct))
    if args.probe:
        conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
        ids = campaign_ids(conn, (datetime.now().date() - timedelta(days=95)).isoformat())
        conn.close()
        j = client.page(to_ms - DAY_MS, to_ms, event_types_body("CAMPAIGN", ids[:BATCH]), 0)
        print(f"probe ok: {len(ids)} campaigns to query; last 24h CAMPAIGN events in first batch: "
              f"{j.get('totalRecords')}")
        return 0

    warehouse_db.init_db()
    started = warehouse_db.now()
    conn = sqlite3.connect(DB, timeout=warehouse_db.BUSY_TIMEOUT_SECONDS)
    ensure_schema(conn)
    ids = campaign_ids(conn, (datetime.now().date() - timedelta(days=95)).isoformat())
    if not ids:
        warehouse_db.log_sync(PLATFORM, started, 0, "degraded", "no campaigns to query (ad_metrics empty?)")
        conn.close()
        return 75
    try:
        seen, new, failures = run(conn, client, acct, from_ms, to_ms, ids, args.resume)
    except Exception as e:  # noqa: BLE001
        warehouse_db.log_sync(PLATFORM, started, 0, "error", str(e)[:300])
        conn.close()
        raise
    conn.close()
    window = f"last {days}d, {len(ids)} campaigns, {seen} events seen, {new} new"
    if failures and seen == 0:
        status, code = "error", 1
    elif failures:
        status, code = "degraded", 0
    elif seen == 0:
        # An account with an automated bid tool changes something every day;
        # an empty pull is not proof of "no changes" (AGENTS.md engineering rule 1).
        status, code = "degraded", 0
    else:
        status, code = "ok", 0
    msg = window if not failures else f"PARTIAL {len(failures)} failed: " + "; ".join(failures[:5]) + " | " + window
    warehouse_db.log_sync(PLATFORM, started, new, status, msg)
    print(f"Amazon ads history: {msg}")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
