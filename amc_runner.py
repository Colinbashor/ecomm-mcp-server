r"""
Amazon Marketing Cloud (AMC) -> warehouse: run saved SQL, load the results.

AMC is not a report API. You send SQL that runs inside Amazon's clean room
against shopper-level ad and purchase events, and get back only aggregates
that pass AMC's privacy thresholds. This script:

  1. reads the queries in amc_queries/*.sql (version-controlled here, not in
     the AMC UI, so a query's history is the git history),
  2. submits each one for a date window as an ad-hoc workflow execution,
  3. polls until it finishes, downloads the CSV result,
  4. replaces that window's rows in the query's own table, amc_<name>,
  5. records every submission in amc_executions (the coverage table).

An execution often takes 15+ minutes and can queue for longer. If one is
still running when --wait-minutes runs out, its id stays in amc_executions
as pending and the NEXT run picks it up instead of submitting a duplicate:
the run logs 'degraded' and exits 75 (a deliberate pause; the pipeline step
sets tolerate_pause).

Read-only towards Amazon: it never changes the ad account. It does create
executions in the AMC instance, which count against AMC's concurrency limit
(10 per instance).

Credentials: the same LWA app and refresh token as the Ads API
(AMAZON_ADS_CLIENT_ID / _SECRET / _REFRESH_TOKEN), plus the AMC instance id
and the advertiser (entity) id. See docs/amazon-marketing-cloud.md.

USAGE:
  python amc_runner.py instances                      # read-only probe: lists AMC instances
  python amc_runner.py run --dry-run                  # what would be submitted; no network
  python amc_runner.py run                            # every query, the last full week
  python amc_runner.py run --period month             # the last full calendar month
  python amc_runner.py run --query ntb_by_campaign --start 2026-11-01 --end 2026-11-30
  python amc_runner.py run --force                    # re-run a window already loaded
"""
from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import json
import io
import os
import re
import sqlite3
import sys
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from dotenv import load_dotenv

from warehouse import db as warehouse_db
from warehouse import net
from warehouse import search_term_class

load_dotenv()
ROOT = Path(__file__).resolve().parent
DB = Path(os.environ.get("WAREHOUSE_DB", ROOT / "warehouse.db"))
QUERY_DIR = ROOT / "amc_queries"

PLATFORM = "amc"
EXIT_PAUSED = 75

REGION_HOSTS = {
    "NA": "https://advertising-api.amazon.com",
    "EU": "https://advertising-api-eu.amazon.com",
    "FE": "https://advertising-api-fe.amazon.com",
}
US_MARKETPLACE = "ATVPDKIKX0DER"

REQUIRED_ENV = ("AMAZON_ADS_CLIENT_ID", "AMAZON_ADS_CLIENT_SECRET",
                "AMAZON_ADS_REFRESH_TOKEN", "AMAZON_AMC_INSTANCE_ID",
                "AMAZON_AMC_ADVERTISER_ID")

# AMC publishes ad and conversion events with up to ~48h delay, so a window
# must end at least this many days before today or it lands light (rule 5).
DATA_LAG_DAYS = 2

# Execution statuses (AMC reporting spec: PENDING, RUNNING, SUCCEEDED, FAILED,
# CANCELLED). SUBMITTED is ours: written before the first status call.
# An unknown status is treated as still pending, and printed.
DONE = "SUCCEEDED"
# REJECTED: AMC refused to run it, e.g. the per-advertiser daily execution cap
# ("too many executions ... today. Please retry after 00:00 UTC"). Final for
# that execution; a later run or backfill submits the window again.
FAILED = frozenset({"FAILED", "CANCELLED", "REJECTED"})
PENDING = frozenset({"SUBMITTED", "PENDING", "RUNNING"})

COVERAGE_DDL = """
CREATE TABLE IF NOT EXISTS amc_executions (
    execution_id  TEXT PRIMARY KEY,
    instance_id   TEXT NOT NULL,
    query_name    TEXT NOT NULL,
    sql_sha256    TEXT NOT NULL,
    window_start  TEXT NOT NULL,
    window_end    TEXT NOT NULL,
    status        TEXT NOT NULL,
    status_reason TEXT,
    submitted_at  TEXT NOT NULL,
    finished_at   TEXT,
    rows_loaded   INTEGER,
    loaded_at     TEXT
);
CREATE INDEX IF NOT EXISTS idx_amcexec_query
    ON amc_executions(query_name, window_start, window_end);
"""

_IDENT = re.compile(r"^[a-z][a-z0-9_]*$")
# Columns the runner adds to every result table. A query must not output them.
META_COLUMNS = ("window_start", "window_end", "execution_id", "synced_at")


# --------------------------------------------------------------------------
# Queries
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Query:
    name: str
    description: str
    sql: str          # single line, comments stripped: what AMC receives
    sha256: str
    # `-- lookback_days: N`: the query runs over the N days ending with the
    # run's window instead of the window itself (repeat purchase needs a year,
    # not a week). None = the run's window.
    lookback_days: int | None = None
    # `-- periods: week,month`: which scheduled runs (--period) include this
    # query. Default week only. An explicit --start/--end or --query ignores it.
    periods: tuple[str, ...] = ("week",)
    # `-- history_months: N`: `backfill` goes back at most N months for this
    # query (tables AMC keeps 13 months; segment membership is current only).
    # None = as far as --since.
    history_months: int | None = None

    def window(self, lo: str, hi: str) -> tuple[str, str]:
        """This query's AMC window for a run window [lo, hi) (hi exclusive)."""
        if not self.lookback_days:
            return lo, hi
        start = date.fromisoformat(hi[:10]) - timedelta(days=self.lookback_days)
        return f"{start.isoformat()}T00:00:00", hi

    @property
    def table(self) -> str:
        return f"amc_{self.name}"

    @property
    def workflow_id(self) -> str:
        """The name this query is saved under in AMC (shown in the AMC UI)."""
        return f"{WORKFLOW_PREFIX}{self.name}"

    @property
    def workflow_sql(self) -> str:
        """The SQL as saved in AMC: a leading block comment says where it
        comes from, so someone browsing the AMC UI knows the file is the
        master copy (an edit made in the UI is overwritten on the next run)."""
        note = f"warehouse amc_queries/{self.name}.sql (edits in AMC are overwritten)"
        if self.description:
            note += f": {self.description}"
        note = note.replace("*/", "* /")
        return f"/* {note} */ {self.sql}"


# Saved AMC workflows are named <prefix><file stem>, so this warehouse's own
# are easy to tell apart from Amazon's samples and anything made by hand in the
# UI. `delete` only ever touches names with this prefix.
WORKFLOW_PREFIX = os.environ.get("AMAZON_AMC_WORKFLOW_PREFIX") or "wh_"
PERIODS = ("week", "month")


def compact_sql(text: str) -> str:
    """AMC takes the query as one line. Drop full-line `--` comments, join the
    rest with single spaces. An inline `--` comment would swallow everything
    after it once the lines are joined, so it is refused rather than guessed
    at (a `--` inside a string literal is refused too; rephrase it)."""
    kept = []
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("--"):
            continue
        if "--" in s:
            raise ValueError(f"inline '--' comment not allowed (put it on its own line): {s[:80]}")
        kept.append(s)
    sql = " ".join(kept).strip().rstrip(";").strip()
    if not sql:
        raise ValueError("query is empty")
    return sql


def parse_query_file(path: Path) -> Query:
    """A query file is plain AMC SQL. Its leading comment lines may carry
    `-- description: ...` and `-- lookback_days: N`. The table name comes
    from the file name."""
    name = path.stem.lower()
    if not _IDENT.match(name):
        raise ValueError(f"{path.name}: file name must be lowercase letters, digits, _")
    text = path.read_text(encoding="utf-8")
    description = ""
    lookback: int | None = None
    periods: tuple[str, ...] = ("week",)
    history: int | None = None
    for line in text.splitlines():
        s = line.strip()
        if not s.startswith("--"):
            if s:
                break
            continue
        m = re.match(r"--\s*description:\s*(.+)", s, re.I)
        if m:
            description = m.group(1).strip()
        m = re.match(r"--\s*lookback_days:\s*(\S+)", s, re.I)
        if m:
            if not m.group(1).isdigit() or int(m.group(1)) < 1:
                raise ValueError(f"{path.name}: lookback_days must be a positive whole number")
            lookback = int(m.group(1))
        m = re.match(r"--\s*history_months:\s*(\S+)", s, re.I)
        if m:
            if not m.group(1).isdigit() or int(m.group(1)) < 1:
                raise ValueError(f"{path.name}: history_months must be a positive whole number")
            history = int(m.group(1))
        m = re.match(r"--\s*periods:\s*(.+)", s, re.I)
        if m:
            periods = tuple(x.strip().lower() for x in m.group(1).split(",") if x.strip())
            bad = [x for x in periods if x not in PERIODS]
            if bad or not periods:
                raise ValueError(f"{path.name}: periods must be from {', '.join(PERIODS)}")
    # {{term_class(col)}} -> the shared brand/competitor/non-brand CASE
    # (warehouse/search_term_classes.json). Expanded before hashing, so
    # editing the rules re-runs the queries that use them.
    sql = compact_sql(search_term_class.expand_macros(text))
    return Query(name, description, sql, hashlib.sha256(sql.encode()).hexdigest(), lookback,
                 periods, history)


def load_queries(directory: Path | None = None, only: list[str] | None = None) -> list[Query]:
    directory = directory or QUERY_DIR
    queries, skipped = [], []
    for p in sorted(directory.glob("*.sql")):
        try:
            queries.append(parse_query_file(p))
        except FileNotFoundError:
            # Uses {{term_class(...)}} but there is no search_term_classes.json
            # yet: skip it rather than fail every other query.
            skipped.append(p.stem)
    if skipped:
        print(f"amc_runner: skipping {len(skipped)} quer{'y' if len(skipped) == 1 else 'ies'} "
              f"that need warehouse/search_term_classes.json ({', '.join(skipped)}); "
              "see docs/search-term-classes.md")
    if only:
        known = {q.name for q in queries}
        unknown = [n for n in only if n not in known]
        if unknown:
            raise SystemExit(f"amc_runner: unknown query {', '.join(unknown)}; "
                             f"have: {', '.join(sorted(known)) or 'none'}")
        queries = [q for q in queries if q.name in only]
    return queries


# --------------------------------------------------------------------------
# Windows
# --------------------------------------------------------------------------

def last_full_week(today: date) -> tuple[date, date]:
    """The latest Monday-Sunday week that ended at least DATA_LAG_DAYS ago."""
    latest_end = today - timedelta(days=DATA_LAG_DAYS)
    sunday = latest_end - timedelta(days=(latest_end.weekday() + 1) % 7)
    return sunday - timedelta(days=6), sunday


def last_full_month(today: date) -> tuple[date, date]:
    """The latest calendar month that ended at least DATA_LAG_DAYS ago."""
    latest_end = today - timedelta(days=DATA_LAG_DAYS)
    first_this = latest_end.replace(day=1)
    if latest_end.month != (latest_end + timedelta(days=1)).month:
        end = latest_end                      # latest_end is itself a month end
    else:
        end = first_this - timedelta(days=1)
    return end.replace(day=1), end


def resolve_window(period: str, start: str | None, end: str | None,
                   today: date) -> tuple[date, date]:
    if start or end:
        if not (start and end):
            raise SystemExit("amc_runner: give both --start and --end, or neither")
        lo, hi = date.fromisoformat(start), date.fromisoformat(end)
        if lo > hi:
            raise SystemExit("amc_runner: --start is after --end")
        if hi > today - timedelta(days=DATA_LAG_DAYS):
            print(f"  WARNING: --end {hi} is inside AMC's ~{DATA_LAG_DAYS}-day data lag; "
                  "the newest days will be light.", flush=True)
        return lo, hi
    return last_full_week(today) if period == "week" else last_full_month(today)


def window_bounds(lo: date, hi: date) -> tuple[str, str]:
    """AMC's window is [start, end) to the second: an inclusive date range
    lo..hi becomes lo 00:00:00 .. (hi + 1 day) 00:00:00."""
    return (f"{lo.isoformat()}T00:00:00",
            f"{(hi + timedelta(days=1)).isoformat()}T00:00:00")


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------

class AmcError(RuntimeError):
    pass


class AmcClient:
    """Thin wrapper over the AMC reporting endpoints. Every call goes through
    net.request (retries 429/5xx and transport drops); a 401 refreshes the
    LWA token once and repeats the call."""

    def __init__(self, host: str, instance_id: str, advertiser_id: str,
                 marketplace_id: str, token_fn=None, sleep=time.sleep):
        self.host = host.rstrip("/")
        self.instance_id = instance_id
        self.advertiser_id = advertiser_id
        self.marketplace_id = marketplace_id
        self._token_fn = token_fn or access_token
        self._token: str | None = None
        self._sleep = sleep

    def _headers(self, content_type: str = "application/json") -> dict:
        # No Amazon-Advertising-API-Scope: the AMC docs call the profile-id
        # header deprecated; AMC is addressed by advertiser + marketplace.
        if self._token is None:
            self._token = self._token_fn()
        return {
            "Authorization": f"Bearer {self._token}",
            "Amazon-Advertising-API-ClientId": os.environ["AMAZON_ADS_CLIENT_ID"],
            "Amazon-Advertising-API-AdvertiserId": self.advertiser_id,
            "Amazon-Advertising-API-MarketplaceId": self.marketplace_id,
            "Content-Type": content_type,
            "Accept": "application/json",
        }

    def _call(self, method: str, path: str, *, vendor_type: str | None = None,
              missing_ok: bool = False, **kwargs) -> dict | None:
        """The guides send application/json; the OpenAPI spec lists a vendor
        media type (application/vnd.amc...v1+json). Which one the live API
        insists on is unconfirmed, so a 415 retries once with the vendor type."""
        url = f"{self.host}{path}"
        content_type = "application/json"
        refreshed = switched = False
        while True:
            resp = net.request(method, url, headers=self._headers(content_type),
                               timeout=120, sleep=self._sleep, **kwargs)
            if resp.status_code == 401 and not refreshed:
                self._token = None        # expired mid-run: refresh once
                refreshed = True
                continue
            if resp.status_code == 415 and vendor_type and not switched:
                content_type = vendor_type
                switched = True
                continue
            break
        # A missing workflow comes back as HTTP 400 "Workflow with ID ... does
        # not exist", not 404 (live, 2026-12-17); accept both.
        if missing_ok and (resp.status_code == 404 or (
                resp.status_code == 400 and "does not exist" in resp.text)):
            return None
        if resp.status_code >= 400:
            raise AmcError(f"{method} {path}: HTTP {resp.status_code}: {resp.text[:300]}")
        return resp.json() if resp.content else {}

    def list_instances(self) -> list[dict]:
        body = self._call("GET", "/amc/instances")
        return body.get("instances", body if isinstance(body, list) else [])

    def list_advertisers(self, instance_id: str) -> list[dict]:
        body = self._call("GET", f"/amc/instances/{instance_id}/advertisers")
        return body.get("advertisers", [])

    WORKFLOW_TYPE = "application/vnd.amcworkflows.v1+json"

    def get_workflow(self, workflow_id: str) -> dict | None:
        out = self._call("GET", f"/amc/reporting/{self.instance_id}/workflows/{workflow_id}",
                         missing_ok=True)
        if out is None:
            return None
        return out.get("workflow", out)

    def list_workflows(self) -> list[dict]:
        found, token = [], None
        while True:
            out = self._call("GET", f"/amc/reporting/{self.instance_id}/workflows",
                             params={"nextToken": token} if token else None) or {}
            found += out.get("workflows") or []
            token = out.get("nextToken")
            if not token:
                return found

    def save_workflow(self, query: Query) -> str:
        """Create or update the saved AMC workflow for this query so it shows
        in the AMC UI by name. Returns "created", "updated" or "unchanged"."""
        wid, sql = query.workflow_id, query.workflow_sql
        current = self.get_workflow(wid)
        body = {"workflowId": wid, "sqlQuery": sql}
        base = f"/amc/reporting/{self.instance_id}/workflows"
        if current is None:
            self._call("POST", base, json=body, vendor_type=self.WORKFLOW_TYPE)
            return "created"
        if " ".join(str(current.get("sqlQuery", "")).split()) == " ".join(sql.split()):
            return "unchanged"
        self._call("PUT", f"{base}/{wid}", json=body, vendor_type=self.WORKFLOW_TYPE)
        return "updated"

    def delete_workflow(self, workflow_id: str) -> None:
        if not workflow_id.startswith(WORKFLOW_PREFIX):
            raise AmcError(f"refusing to delete {workflow_id}: not a {WORKFLOW_PREFIX}* query")
        self._call("DELETE", f"/amc/reporting/{self.instance_id}/workflows/{workflow_id}")

    def submit(self, query: Query, start: str, end: str,
               workflow_id: str | None = None) -> str:
        # A saved workflow runs by its top-level "workflowId"; without one the
        # SQL goes inline under "workflow" (an ad-hoc run, not listed by name
        # in the AMC UI).
        body = {
            **({"workflowId": workflow_id} if workflow_id
               else {"workflow": {"sqlQuery": query.sql}}),
            "timeWindowType": "EXPLICIT",
            "timeWindowStart": start,
            "timeWindowEnd": end,
            "timeWindowTimeZone": os.environ.get("AMAZON_AMC_TIMEZONE") or "America/New_York",
        }
        out = self._call("POST", f"/amc/reporting/{self.instance_id}/workflowExecutions",
                         json=body,
                         vendor_type="application/vnd.amcworkflowexecutions.v1+json")
        exec_id = execution_id_of(out)
        if not exec_id:
            raise AmcError(f"submit {query.name}: no execution id in response: {str(out)[:300]}")
        return str(exec_id)

    def status(self, execution_id: str) -> tuple[str, str]:
        out = self._call("GET", f"/amc/reporting/{self.instance_id}"
                                f"/workflowExecutions/{execution_id}")
        out = out.get("workflowExecution", out)
        status = str(out.get("status", "")).upper()
        # The spec has no top-level failure reason, so keep what there is:
        # warnings, and on failure the whole response.
        warnings = "; ".join(str(w.get("message", w)) for w in out.get("warnings") or [])
        # A REJECTED/FAILED execution carries a top-level statusReason (seen
        # live 2026-12-17); keep it first, then the rest of the response.
        if status in FAILED:
            reason = str(out.get("statusReason") or "") or json.dumps(out)
        else:
            reason = warnings
        return status, reason[:500]

    def download(self, execution_id: str) -> list[str]:
        out = self._call("GET", f"/amc/reporting/{self.instance_id}"
                                f"/workflowExecutions/{execution_id}/downloadUrls")
        urls = out.get("downloadUrls") or []
        texts = []
        for url in urls:
            # Pre-signed S3 URL: no Ads headers (they would break the signature).
            resp = net.request("GET", url, timeout=300, sleep=self._sleep)
            if resp.status_code >= 400:
                raise AmcError(f"download {execution_id}: HTTP {resp.status_code}")
            texts.append(decode_result(resp.content))
        return texts


def execution_id_of(response: dict) -> str | None:
    """The spec wraps the created execution as {"workflowExecution": {...}};
    the guide samples show it flat. Accept both."""
    inner = response.get("workflowExecution")
    if isinstance(inner, dict) and inner.get("workflowExecutionId"):
        return str(inner["workflowExecutionId"])
    value = response.get("workflowExecutionId")
    return str(value) if value else None


def decode_result(content: bytes) -> str:
    """Results are CSV; whether a part can arrive gzipped is undocumented, so
    sniff the gzip magic bytes rather than trust a header."""
    if content[:2] == b"\x1f\x8b":
        content = gzip.decompress(content)
    return content.decode("utf-8-sig")


def access_token() -> str:
    resp = net.request("POST", "https://api.amazon.com/auth/o2/token", data={
        "grant_type": "refresh_token",
        "refresh_token": os.environ["AMAZON_ADS_REFRESH_TOKEN"],
        "client_id": os.environ["AMAZON_ADS_CLIENT_ID"],
        "client_secret": os.environ["AMAZON_ADS_CLIENT_SECRET"],
    }, timeout=60)
    if resp.status_code >= 400:
        raise AmcError(f"LWA token refresh: HTTP {resp.status_code}: {resp.text[:200]}")
    return resp.json()["access_token"]


# --------------------------------------------------------------------------
# Loading
# --------------------------------------------------------------------------

def normalize_column(name: str) -> str:
    col = re.sub(r"[^a-z0-9]+", "_", name.strip().lower()).strip("_")
    if not col:
        raise ValueError(f"result column {name!r} has no usable name")
    if col[0].isdigit():
        col = f"c_{col}"
    return col


def _coerce(value: str):
    """CSV gives strings. Store numbers as numbers so SUM/AVG work, and an
    empty cell as NULL. (Ad-hoc runs DROP rows under AMC's privacy threshold;
    nothing here marks them, so totals over a result can be below the
    account's real totals.)"""
    if value is None or value == "":
        return None
    try:
        return int(value)
    except ValueError:
        pass
    try:
        return float(value)
    except ValueError:
        return value


def parse_results(texts: list[str]) -> tuple[list[str], list[tuple]]:
    """Parse one or more CSV parts with the same header into (columns, rows)."""
    columns: list[str] | None = None
    rows: list[tuple] = []
    for text in texts:
        reader = csv.reader(io.StringIO(text))
        header = next(reader, None)
        if header is None:
            continue
        cols = [normalize_column(h) for h in header]
        if len(set(cols)) != len(cols):
            raise ValueError(f"duplicate result columns after normalizing: {cols}")
        clash = set(cols) & set(META_COLUMNS)
        if clash:
            raise ValueError(f"result uses reserved column name(s): {sorted(clash)}")
        if columns is None:
            columns = cols
        elif cols != columns:
            raise ValueError("result parts have different headers")
        rows.extend(tuple(_coerce(v) for v in r) for r in reader if r)
    return columns or [], rows


def ensure_result_table(conn: sqlite3.Connection, table: str, columns: list[str]) -> None:
    """Create amc_<name> on first load; add any column a changed query now
    returns. Columns are untyped (SQLite stores what _coerce gives it)."""
    if not _IDENT.match(table):
        raise ValueError(f"bad table name {table!r}")
    conn.execute(
        f'CREATE TABLE IF NOT EXISTS "{table}" ('
        "window_start TEXT NOT NULL, window_end TEXT NOT NULL, "
        "execution_id TEXT NOT NULL, synced_at TEXT NOT NULL)")
    conn.execute(f'CREATE INDEX IF NOT EXISTS "idx_{table}_window" '
                 f'ON "{table}"(window_start, window_end)')
    have = {r[1] for r in conn.execute(f'PRAGMA table_info("{table}")')}
    for col in columns:
        if col not in have:
            conn.execute(f'ALTER TABLE "{table}" ADD COLUMN "{col}"')


def load_result(conn: sqlite3.Connection, query: Query, lo: str, hi: str,
                execution_id: str, columns: list[str], rows: list[tuple]) -> int:
    """Replace the window's rows for this query in one transaction, so a
    reader never sees half a window."""
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    all_cols = list(META_COLUMNS) + columns
    col_sql = ", ".join(f'"{c}"' for c in all_cols)
    marks = ", ".join("?" for _ in all_cols)
    with conn:
        ensure_result_table(conn, query.table, columns)
        conn.execute(f'DELETE FROM "{query.table}" WHERE window_start=? AND window_end=?',
                     (lo, hi))
        conn.executemany(
            f'INSERT INTO "{query.table}" ({col_sql}) VALUES ({marks})',
            [(lo, hi, execution_id, stamp) + r for r in rows])
        conn.execute(
            "UPDATE amc_executions SET rows_loaded=?, loaded_at=? WHERE execution_id=?",
            (len(rows), stamp, execution_id))
    return len(rows)


# --------------------------------------------------------------------------
# Run
# --------------------------------------------------------------------------

def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(COVERAGE_DDL)


def _record_status(conn, execution_id: str, status: str, reason: str) -> None:
    finished = (datetime.now(timezone.utc).isoformat(timespec="seconds")
                if status == DONE or status in FAILED else None)
    with conn:
        conn.execute(
            "UPDATE amc_executions SET status=?, status_reason=?, "
            "finished_at=COALESCE(finished_at, ?) WHERE execution_id=?",
            (status, reason or None, finished, execution_id))


def existing_execution(conn, instance_id: str, query: Query, lo: str, hi: str):
    """The execution to reuse for this query+window instead of submitting:
    one already loaded with the same SQL, or one still pending."""
    return conn.execute(
        "SELECT execution_id, status, loaded_at FROM amc_executions "
        "WHERE instance_id=? AND query_name=? AND sql_sha256=? "
        "AND window_start=? AND window_end=? "
        "AND (loaded_at IS NOT NULL OR status IN (%s)) "
        "ORDER BY submitted_at DESC LIMIT 1" % ",".join("?" * len(PENDING)),
        (instance_id, query.name, query.sha256, lo, hi, *sorted(PENDING))).fetchone()


def submit_and_record(conn, client, q: Query, lo: str, hi: str, workflow_id: str | None) -> str:
    exec_id = client.submit(q, lo, hi, workflow_id=workflow_id)
    with conn:
        conn.execute(
            "INSERT INTO amc_executions (execution_id, instance_id, query_name, "
            "sql_sha256, window_start, window_end, status, submitted_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (exec_id, client.instance_id, q.name, q.sha256, lo, hi, "SUBMITTED",
             datetime.now(timezone.utc).isoformat(timespec="seconds")))
    return exec_id


def submitted_today(conn, instance_id: str, now: datetime | None = None) -> int:
    """Executions this warehouse submitted since 00:00 UTC (AMC's cap resets
    then). Runs started outside this warehouse (the AMC UI) are not counted."""
    now = now or datetime.now(timezone.utc)
    day = now.strftime("%Y-%m-%d")
    return conn.execute(
        "SELECT COUNT(*) FROM amc_executions WHERE instance_id=? AND submitted_at >= ?",
        (instance_id, day)).fetchone()[0]


def month_windows(since: date, until: date) -> list[tuple[date, date]]:
    """Calendar months [first, last] from `since`'s month through the month
    containing `until`, both inclusive."""
    out, d = [], since.replace(day=1)
    while d <= until:
        nxt = (d.replace(day=28) + timedelta(days=4)).replace(day=1)
        out.append((d, nxt - timedelta(days=1)))
        d = nxt
    return out


def backfill_plan(conn, instance_id: str, queries: list[Query], since: date,
                  today: date) -> list[tuple[Query, str, str]]:
    """Every (query, month window) from `since` through the last full month
    that has no loaded or pending execution with the query's current SQL,
    newest month first (recent history is the most useful if the budget runs
    out). Respects each query's history_months."""
    last_lo, last_hi = last_full_month(today)
    todo = []
    for m_lo, m_hi in reversed(month_windows(since, last_hi)):
        for q in queries:
            if q.history_months:
                floor = (last_lo.replace(day=1) - timedelta(days=31 * (q.history_months - 1))).replace(day=1)
                if m_lo < floor:
                    continue
            lo, hi = q.window(*window_bounds(m_lo, m_hi))
            if not existing_execution(conn, instance_id, q, lo, hi):
                todo.append((q, lo, hi))
    return todo


@dataclass
class Outcome:
    loaded: int = 0
    rows: int = 0
    skipped: int = 0
    pending: list[str] = None
    failures: list[str] = None

    def __post_init__(self):
        self.pending = self.pending or []
        self.failures = self.failures or []


def run(conn: sqlite3.Connection, client: AmcClient, queries: list[Query],
        lo: str, hi: str, *, force: bool, wait_minutes: float,
        poll_seconds: float = 60, clock=time.monotonic, submit: bool = True) -> Outcome:
    """submit=False only resumes executions already pending (any window):
    `backfill` uses it so the wait step never submits past the daily budget."""
    out = Outcome()
    # execution id -> (query, window start, window end) to wait on this run
    waiting: dict[str, tuple[Query, str, str]] = {}

    # Executions left pending by an earlier run whose window is no longer the
    # current one (last week's run timed out, the period has moved on): poll
    # and load them too, or they would be orphaned. Only while the query file
    # still has the same SQL; otherwise the result would land under SQL that
    # no longer produces it.
    by_name = {q.name: q for q in queries}
    for exec_id, name, sha, w_lo, w_hi in conn.execute(
            "SELECT execution_id, query_name, sql_sha256, window_start, window_end "
            "FROM amc_executions WHERE instance_id=? AND loaded_at IS NULL "
            "AND status IN (%s)" % ",".join("?" * len(PENDING)),
            (client.instance_id, *sorted(PENDING))).fetchall():
        q = by_name.get(name)
        if q and q.sha256 == sha and (not submit or (w_lo, w_hi) != q.window(lo, hi)):
            print(f"  {name}: resuming pending execution {exec_id} "
                  f"for earlier window {w_lo[:10]}..{w_hi[:10]}", flush=True)
            waiting[exec_id] = (q, w_lo, w_hi)

    for q in (queries if submit else []):
        q_lo, q_hi = q.window(lo, hi)
        prior = None if force else existing_execution(conn, client.instance_id, q, q_lo, q_hi)
        if prior and prior[2]:
            print(f"  {q.name}: already loaded for {q_lo[:10]}..{q_hi[:10]} "
                  f"(execution {prior[0]}); --force to re-run", flush=True)
            out.skipped += 1
            continue
        if prior:
            print(f"  {q.name}: resuming pending execution {prior[0]}", flush=True)
            waiting[prior[0]] = (q, q_lo, q_hi)
            continue
        # Save the query in AMC under its name and run it by that name. If the
        # save fails, still run it inline so the data keeps flowing, but count
        # it as a failure (degraded) so the broken save gets noticed.
        wid = None
        try:
            action = client.save_workflow(q)
            wid = q.workflow_id
            if action != "unchanged":
                print(f"  {q.name}: {action} saved AMC query {wid}", flush=True)
        except Exception as e:  # noqa: BLE001
            out.failures.append(f"{q.name}: save workflow: {str(e)[:150]}")
            print(f"  {q.name}: saving AMC query FAILED, running inline: {str(e)[:150]}",
                  flush=True)
        try:
            exec_id = submit_and_record(conn, client, q, q_lo, q_hi, wid)
        except Exception as e:  # noqa: BLE001 — one query must not stop the rest
            out.failures.append(f"{q.name}: submit: {str(e)[:150]}")
            print(f"  {q.name}: submit FAILED: {str(e)[:150]}", flush=True)
            continue
        print(f"  {q.name}: submitted execution {exec_id}", flush=True)
        waiting[exec_id] = (q, q_lo, q_hi)

    deadline = clock() + wait_minutes * 60
    while waiting:
        for exec_id in list(waiting):
            q, w_lo, w_hi = waiting[exec_id]
            name = q.name
            try:
                status, reason = client.status(exec_id)
            except Exception as e:  # noqa: BLE001
                out.failures.append(f"{name}: status: {str(e)[:150]}")
                del waiting[exec_id]
                continue
            _record_status(conn, exec_id, status, reason)
            if status == DONE:
                del waiting[exec_id]
                try:
                    columns, rows = parse_results(client.download(exec_id))
                    n = load_result(conn, q, w_lo, w_hi, exec_id, columns, rows)
                except Exception as e:  # noqa: BLE001
                    out.failures.append(f"{name}: load: {str(e)[:150]}")
                    print(f"  {name}: load FAILED: {str(e)[:150]}", flush=True)
                    continue
                out.loaded += 1
                out.rows += n
                print(f"  {name}: loaded {n} rows into {q.table}", flush=True)
            elif status in FAILED:
                del waiting[exec_id]
                out.failures.append(f"{name}: {status} {reason[:150]}")
                print(f"  {name}: {status}: {reason[:200]}", flush=True)
            elif status not in PENDING:
                # An unknown status is kept pending, but said out loud: if AMC
                # renames a status this must not loop silently for ever.
                print(f"  {name}: unrecognised status {status!r}; still waiting", flush=True)
        if not waiting:
            break
        if clock() >= deadline:
            out.pending = [f"{q.name} ({e})" for e, (q, _, _) in waiting.items()]
            break
        client._sleep(poll_seconds)
    return out


def status_for(out: Outcome) -> tuple[str, int]:
    """(sync_log status, exit code). Failures with nothing loaded -> error;
    failures with something loaded -> degraded; only waits left -> degraded
    and exit 75 so the next run resumes; otherwise ok."""
    if out.failures:
        return ("error", 1) if out.loaded == 0 else ("degraded", 1)
    if out.pending:
        return "degraded", EXIT_PAUSED
    return "ok", 0


def require_env() -> None:
    missing = [k for k in REQUIRED_ENV if not os.environ.get(k)]
    if missing:
        raise SystemExit(
            "amc_runner: missing required env var(s): " + ", ".join(missing)
            + ". See docs/amazon-marketing-cloud.md (Setup).")


def make_client() -> AmcClient:
    region = os.environ.get("AMAZON_ADS_REGION", "NA")
    if region not in REGION_HOSTS:
        raise SystemExit(f"amc_runner: AMAZON_ADS_REGION must be one of {sorted(REGION_HOSTS)}")
    return AmcClient(REGION_HOSTS[region], os.environ["AMAZON_AMC_INSTANCE_ID"],
                     os.environ["AMAZON_AMC_ADVERTISER_ID"],
                     os.environ.get("AMAZON_AMC_MARKETPLACE_ID") or US_MARKETPLACE)


def cmd_instances() -> int:
    for k in ("AMAZON_ADS_CLIENT_ID", "AMAZON_ADS_CLIENT_SECRET",
              "AMAZON_ADS_REFRESH_TOKEN", "AMAZON_AMC_ADVERTISER_ID"):
        if not os.environ.get(k):
            raise SystemExit(f"amc_runner instances: {k} is not set")
    region = os.environ.get("AMAZON_ADS_REGION", "NA")
    client = AmcClient(REGION_HOSTS[region], os.environ.get("AMAZON_AMC_INSTANCE_ID", ""),
                       os.environ["AMAZON_AMC_ADVERTISER_ID"],
                       os.environ.get("AMAZON_AMC_MARKETPLACE_ID") or US_MARKETPLACE)
    instances = client.list_instances()
    if not instances:
        print("No AMC instances visible. Accept the AMC terms in the console with this "
              "login, then retry; a new self-service instance takes ~5 minutes.")
        return 1
    keep = ("instanceId", "instanceName", "instanceType", "creationStatus",
            "advertiserTypes", "entities")
    for inst in instances:
        print("  " + ", ".join(f"{k}={inst[k]}" for k in keep if k in inst))
        if str(inst.get("creationStatus", "")).upper() == "COMPLETED":
            for adv in client.list_advertisers(inst["instanceId"]):
                print("      advertiser " + ", ".join(
                    f"{k}={adv[k]}" for k in ("id", "name", "type", "marketplaceId",
                                             "countryCode") if k in adv))
    return 0


def cmd_backfill(args) -> int:
    """Submit missing monthly windows back to --since, up to the daily budget,
    then wait on and load everything pending (the same resume as `run`)."""
    queries = load_queries(only=[s.strip() for s in args.query.split(",")] if args.query else None)
    if not args.query:
        queries = [q for q in queries if "month" in q.periods]
    since = date.fromisoformat(args.since + "-01" if len(args.since) == 7 else args.since)
    require_env()
    warehouse_db.init_db()
    started = warehouse_db.now()
    conn = sqlite3.connect(DB, timeout=warehouse_db.BUSY_TIMEOUT_SECONDS)
    ensure_schema(conn)
    client = make_client()
    todo = backfill_plan(conn, client.instance_id, queries, since, date.today())
    budget = max(0, args.daily_limit - submitted_today(conn, client.instance_id))
    print(f"AMC backfill: {len(todo)} month windows missing since {since}; "
          f"{budget} submissions left in today's budget ({args.daily_limit}/day)", flush=True)
    if args.dry_run:
        for q, lo, hi in todo[:50]:
            print(f"  {q.name}: {lo[:10]}..{hi[:10]}")
        conn.close()
        return 0
    saved: dict[str, str | None] = {}
    failures: list[str] = []
    submitted = 0
    for q, lo, hi in todo[:budget]:
        if q.name not in saved:
            try:
                client.save_workflow(q)
                saved[q.name] = q.workflow_id
            except Exception as e:  # noqa: BLE001
                saved[q.name] = None
                failures.append(f"{q.name}: save workflow: {str(e)[:150]}")
        try:
            submit_and_record(conn, client, q, lo, hi, saved[q.name])
            submitted += 1
        except Exception as e:  # noqa: BLE001
            failures.append(f"{q.name} {lo[:10]}: submit: {str(e)[:150]}")
    print(f"  submitted {submitted}; {max(0, len(todo) - submitted)} left for later days", flush=True)
    lo, hi = window_bounds(*last_full_month(date.today()))
    try:
        out = run(conn, client, queries, lo, hi, force=False, wait_minutes=args.wait_minutes,
                  submit=False)
    finally:
        conn.close()
    out.failures = failures + out.failures
    status, code = status_for(out)
    left = max(0, len(todo) - submitted)
    if left and status == "ok":
        status, code = "degraded", 75   # more history to fetch on later days
    msg = (f"backfill since {since}: submitted {submitted}, {left} windows left; "
           f"{out.loaded} loaded ({out.rows} rows)")
    if out.pending:
        msg += f", {len(out.pending)} still running"
    if out.failures:
        msg += f", {len(out.failures)} FAILED: " + "; ".join(out.failures[:10])
    warehouse_db.log_sync(PLATFORM, started, out.rows, status, msg[:1000])
    print(f"AMC: {status}: {msg}")
    return code


def cmd_save(args) -> int:
    """Save (create or update) every query as a named AMC workflow without
    running anything, then list this warehouse's saved workflows."""
    queries = load_queries(only=[s.strip() for s in args.query.split(",")] if args.query else None)
    require_env()
    client = make_client()
    failed = 0
    for q in queries:
        try:
            print(f"  {q.workflow_id}: {client.save_workflow(q)}", flush=True)
        except Exception as e:  # noqa: BLE001
            failed += 1
            print(f"  {q.workflow_id}: FAILED: {str(e)[:200]}", flush=True)
    ours = sorted(w.get("workflowId", "") for w in client.list_workflows()
                  if str(w.get("workflowId", "")).startswith(WORKFLOW_PREFIX))
    known = {q.workflow_id for q in load_queries()}
    stale = [w for w in ours if w not in known]
    if stale and args.prune:
        for w in stale:
            try:
                client.delete_workflow(w)
                print(f"  {w}: deleted (no file in amc_queries/)", flush=True)
            except Exception as e:  # noqa: BLE001
                failed += 1
                print(f"  {w}: delete FAILED: {str(e)[:200]}", flush=True)
        ours = [w for w in ours if w not in stale]
        stale = []
    print(f"AMC: {len(ours)} saved {WORKFLOW_PREFIX}* queries in instance {client.instance_id}"
          + (f"; no file for: {', '.join(stale)} (--prune deletes them)" if stale else ""))
    return 1 if failed else 0


def cmd_run(args) -> int:
    queries = load_queries(only=[s.strip() for s in args.query.split(",")] if args.query else None)
    if not args.query and not (args.start or args.end):
        # Scheduled run: only the queries tagged for this period.
        queries = [q for q in queries if args.period in q.periods]
    if not queries:
        raise SystemExit(f"amc_runner: no queries in {QUERY_DIR} for --period {args.period}")
    lo_d, hi_d = resolve_window(args.period, args.start, args.end, date.today())
    lo, hi = window_bounds(lo_d, hi_d)
    print(f"AMC: {len(queries)} quer{'y' if len(queries) == 1 else 'ies'}, "
          f"window {lo_d} .. {hi_d} (inclusive)", flush=True)
    if args.dry_run:
        for q in queries:
            extra = f"  lookback {q.lookback_days}d" if q.lookback_days else ""
            extra += f"  periods {','.join(q.periods)}"
            print(f"  {q.name} -> {q.table}  AMC {q.workflow_id}  sha {q.sha256[:12]}{extra}"
                  f"  {q.description}")
            print(f"    {q.sql[:300]}{'...' if len(q.sql) > 300 else ''}")
        print("Dry run: nothing submitted.")
        return 0

    require_env()
    warehouse_db.init_db()
    started = warehouse_db.now()
    conn = sqlite3.connect(DB, timeout=warehouse_db.BUSY_TIMEOUT_SECONDS)
    ensure_schema(conn)
    try:
        out = run(conn, make_client(), queries, lo, hi,
                  force=args.force, wait_minutes=args.wait_minutes)
    except Exception as e:  # noqa: BLE001
        conn.close()
        warehouse_db.log_sync(PLATFORM, started, 0, "error", str(e)[:500])
        raise
    conn.close()

    status, code = status_for(out)
    msg = (f"{lo_d}..{hi_d}: {out.loaded} loaded ({out.rows} rows), "
           f"{out.skipped} already loaded")
    if out.pending:
        msg += f", {len(out.pending)} still running: " + "; ".join(out.pending)
    if out.failures:
        msg += f", {len(out.failures)} FAILED: " + "; ".join(out.failures)
    warehouse_db.log_sync(PLATFORM, started, out.rows, status, msg[:1000])
    print(f"AMC: {status}: {msg}")
    return code


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("instances", help="read-only: list the AMC instances this login sees")
    r = sub.add_parser("run", help="submit queries for a window and load the results")
    r.add_argument("--query", help="comma-separated query names (file stems); default all")
    r.add_argument("--period", choices=("week", "month"), default="week",
                   help="last full Mon-Sun week (default) or calendar month, "
                        f"ending at least {DATA_LAG_DAYS} days ago")
    r.add_argument("--start", help="YYYY-MM-DD, inclusive (with --end, overrides --period)")
    r.add_argument("--end", help="YYYY-MM-DD, inclusive")
    r.add_argument("--wait-minutes", type=float, default=90,
                   help="how long to poll before leaving executions pending (default 90)")
    r.add_argument("--force", action="store_true",
                   help="submit even if this query+window is already loaded")
    r.add_argument("--dry-run", action="store_true",
                   help="print the queries and window; no network, no database")
    sv = sub.add_parser("save", help="save every query as a named AMC workflow "
                                      f"({WORKFLOW_PREFIX}<name>) without running it")
    sv.add_argument("--query", help="comma-separated query names; default all")
    sv.add_argument("--prune", action="store_true",
                    help=f"also delete saved {WORKFLOW_PREFIX}* queries whose file is gone "
                         "(never touches queries without that prefix)")
    b = sub.add_parser("backfill", help="submit missing monthly windows back to --since, "
                                        "within a daily budget, then load what finishes")
    b.add_argument("--since", default="2024-01", help="YYYY-MM (default 2024-01)")
    b.add_argument("--query", help="comma-separated query names; default every month-tagged query")
    b.add_argument("--daily-limit", type=int,
                   default=int(os.environ.get("AMAZON_AMC_DAILY_LIMIT") or 350),
                   help="most submissions per UTC day counting today's earlier ones "
                        "(AMC rejected past ~455/day on 2026-12-17; default 350 leaves room)")
    b.add_argument("--wait-minutes", type=float, default=60)
    b.add_argument("--dry-run", action="store_true", help="list what would be submitted")
    args = p.parse_args(argv)
    if args.cmd == "instances":
        return cmd_instances()
    if args.cmd == "backfill":
        return cmd_backfill(args)
    if args.cmd == "save":
        return cmd_save(args)
    return cmd_run(args)


if __name__ == "__main__":
    sys.exit(main())
