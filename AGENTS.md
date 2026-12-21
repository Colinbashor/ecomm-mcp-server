# AGENTS.md — orientation for AI coding agents

You are working on a **local e-commerce data warehouse**: a set of connectors
that pull marketing and commerce data from ~16 platforms into one SQLite file,
plus an MCP server that exposes it read-only so an assistant can answer
questions about the business in plain English.

This file exists because the connectors are the easy half. The hard half is the
accumulated knowledge of how each API misleads you — and most items below were
learned by shipping a wrong number first. Read the relevant section before
touching a connector, and add to it when you learn something new.

If you only read one thing: **an empty result and a broken pull look identical,
and so do a partial period and a genuinely bad week.** Most rules here exist to
tell those apart.

## Which guide do you need?

| You are... | Read |
|---|---|
| Answering a question from the data (you have the MCP tools or a shell) | [docs/agent-guide.md](docs/agent-guide.md) |
| Looking for which table holds something | [docs/data-dictionary.md](docs/data-dictionary.md) |
| Changing code or adding a connector | this file, then the platform's `docs/<platform>.md` |
| Setting this up for someone for the first time | [SETUP_AGENT.md](SETUP_AGENT.md): the secrets rules, the setup phases and the checks for each |
| Changing or adding documentation | [docs/maintaining-docs.md](docs/maintaining-docs.md) |

## The documentation rule

**Every change you make is documented where the next agent will look for it, in the same
commit.** That covers code, flags, environment variables, tables and columns, behaviour, and
anything you learned that is not obvious from the code, including a trap you found without
changing a line. The place is the page that owns the subject:

- a platform's behaviour, setup, usage, tables, traps and tests: `docs/<platform>.md`
- a table or view: its row in [docs/data-dictionary.md](docs/data-dictionary.md)
- a cross-cutting rule or the MCP server's behaviour: this file
- an environment variable: `.env.example`, and the platform page's Setup section
- an MCP tool: README, [docs/agent-guide.md](docs/agent-guide.md) and the MCP section below
- the README stays an index: add a row, do not grow its body

[docs/maintaining-docs.md](docs/maintaining-docs.md) has the full checklist by kind of change,
the page template, and the commands that catch the usual omissions. Mark every claim you add
as *verified on YYYY-MM-DD* or *assumed*. A change without its documentation is unfinished, so say
in your commit message which docs you updated, or why none needed it.

---

## Layout

```
run_sync.py            drives the 6 shared-table connectors (see below)
<platform>_sync.py     standalone syncs, each owning its own tables
shopify_bulk_backfill.py  one-off Shopify order history via Bulk Operations; writes
                       the shared `orders` rows exactly as the connector does
warehouse/
  db.py                connection helpers, WAL, migrations
  schema.sql           the shared core tables
  connectors/          the 6 that write shared `orders` / `ad_metrics`
  brand_analytics.py   shared Amazon report runner (seller or vendor token: SPAPI_BA_ACCOUNT)
  amazon_vendor.py     Vendor Central token + report plumbing (SPAPI_VENDOR_REFRESH_TOKEN)
  vendor_agreements.py reads your local, gitignored vendor_agreements.json
  search_term_class.py brand / competitor / non-brand rules (your local search_term_classes.json)
  product_keys.py      sku_key / match_key normalization (catalog_sync.py + product_lookup)
  notify.py            optional Slack / Google Chat / email notifications
  drive.py             in-place Google Sheet/Drive file replace with bounded retry
  net.py               shared retry: net.request() for requests calls, net.retry_call() for client libraries
amc_runner.py          Amazon Marketing Cloud: runs amc_queries/*.sql, loads amc_<query> tables
server.py              MCP server (7 read-only tools + opt-in Sheets write set; stdio, or --http)
*_mutate.py            WRITE-capable ad-account scripts (google, meta, amazon); dry-run unless --execute
google_ads_audit.py, meta_ads_audit.py, ga4_tracking_audit.py
                       READ-ONLY audit reports -> reports/<name>/<date>.md (gitignored)
.claude/skills/        Claude Code skills for the three audits
tiktok_promotions.py   WRITE-capable TikTok Shop fixed-price promotions; dry-run unless --apply
feed_labels.py         custom-label logic shared by the next two (no I/O beyond SQLite)
merchant_center_labels_export.py, gmc_promotions_sync.py, meta_catalog_labels_sync.py
                       WRITE-capable feed sheets / catalog labels; dry-run unless --execute
google_sheets_script.py  Sheets/Apps Script writes behind the opt-in MCP tools
backup_db.py           rotating, verified local backups of warehouse.db
offsite_backup.py      optional: weekly zip (+ extra DBs) to a no-overwrite GCS bucket
pipeline_runner.py     runs the scheduled steps from pipeline.json (template:
                       pipeline.example.json): waves, per-step tree-kill timeouts
warehouse_health.py    read-only ERROR / DEGRADED / WARN checks (config: health.json)
health_alerts.py       notifies via notify.py only when health CHANGES
env_check.py           which .env keys are set/empty/missing; NEVER prints a value
SETUP_AGENT.md         instructions for an AI assistant doing a first-time setup
bq_mirror_sync.py      optional: mirror SQLite tables into BigQuery (registry in
                       bq_mirror_registry.py; needs google-cloud-bigquery)
make_cert.py           self-signed TLS cert for --http (writes certs/)
serve_mcp.bat          Windows keep-alive loop for the team --http server
SHARING.md             team/HTTP setup: token, HostGuard, certs, mcp-remote
*_auth.py              one-time OAuth helpers (google, google_sheets, amazon, tiktok, klaviyo)
docs/<platform>.md     per-platform setup + traps  <- READ BEFORE EDITING
docs/operations.md     notify.py, backup_db.py, offsite_backup.py, disk_probe.py,
                       bq_mirror_sync.py (non-connector utilities)
docs/health.md         pipeline_runner, warehouse_health, health_alerts, scheduling
docs/health-alerts.md  what to do for each alert line ([playbook N] in health_alerts.py)
docs/agent-guide.md    how an assistant queries the warehouse and reports on it
docs/data-dictionary.md  every table/view: writer script, key, time column, page
docs/maintaining-docs.md  the docs-update procedure: checklist by change, page template
tests/                 hermetic; no network, no database file
```

`run_sync.py` drives `google`, `meta`, `amazon` (ads), `amazon_orders`,
`shopify`, `tiktok` — the ones sharing `orders` and `ad_metrics`. Everything
else is a standalone script owning its own tables, so one failure stays
isolated. The one exception is `shopify_bulk_backfill.py`, a one-off history
loader that writes the shared `orders` table (and the Shopify side tables)
through the Shopify connector's own row helpers. Change the connector's query
fields and its bulk query must change with them; a test fails until it does.

**A connector is skipped, not failed, when its credentials are absent.** That is
deliberate: someone running three platforms should not see errors for the nine
they never configured.

---

## Setup and commands

```bash
pip install -r requirements.txt -r requirements-dev.txt
cp .env.example .env          # then fill in only the platforms you want
python -m pytest -q           # hermetic, seconds, no credentials needed
python server.py              # stdio MCP server
```

Where a script offers `--dry-run` or `--probe`, **use it first.** A probe costs
one request and usually tells you a scope is missing, which is the real problem
far more often than the error message suggests. Not every script has one,
and the scripts that write to a platform (`*_mutate.py`, the label and
promotion exports) are dry runs unless given `--execute`; check the script's
`--help` or its `docs/<platform>.md` Usage section. `run_sync.py` has
neither — use `--sample` to exercise the pipeline without credentials, or
`--only <one>` with a short window.

---

## The data rules

These are cross-cutting. Violating one produces a plausible number, which is
worse than a crash.

**1. Average ratios; never sum them.** Impression share, conversion rate, CTR,
per-unit averages. Summing seven days of a rate yields a meaningless number that
still looks approximately reasonable.

**2. Never add revenue across ad platforms.** Each platform reports what it
claims credit for, on its own attribution window, and those claims overlap each
other and the order feed. Ad-platform revenue belongs inside that platform's own
ROAS and nowhere else. Totals come from order feeds.

**3. Know which tables can never be rebuilt.** Many endpoints return only
*current* state — inventory, search rank, price, catalog flags, on-site
placement, best-seller rank. For those, history exists *only* because a
scheduled run stored it, and there is no backfill, ever. Two consequences: never
delete those rows, and if a daily run silently stops, that window is gone
permanently. Back them up on a different schedule from tables you can re-pull.

**4. Every API has a retention floor, and out-of-range is not an error.** Ad
platforms cap lookback (commonly 90 days to ~3 years); report APIs cancel
requests for periods they no longer hold. An empty response usually means
"outside retention", not "broken". Find the floor by walking backwards until the
API refuses, then record it in `docs/<platform>.md`.

**5. A period that just closed is often not published yet.** Pull a week the
morning after it ends and you may silently get six days. The report succeeds,
the number lands 10–20% light, and nothing looks wrong. Record what you *asked
for* next to what you received, and re-pull later rather than trusting one
attempt.

**6. Absence of rows can never be your resume marker.** Reports legitimately
omit entities with no activity, so "no rows for X" is indistinguishable from
"never requested X" — and a resume built on it re-requests those entities
forever. Keep a coverage table recording what was requested and what returned.

**7. Percent vs fraction differs between sibling reports on one API.** One
report returns `14.29` where its neighbour returns `0.1429` for the same kind of
quantity. Normalize at ingest and name the column for its unit.

**8. Deduplicate before counting.** The same physical thing is often reported
under several identifiers — one stock pool under multiple SKU aliases, one
product under multiple variant ids. Summing rows overstates by tens of percent.
Group by the identifier for the *physical* thing.

**9. A status column may not mean what its name suggests.** Settlement status is
not order validity; payment status is not fulfillment status. A filter that
looks right can select ~100% of an old period and ~0% of a current one, which
manufactures a fake trend. Check the distribution across both old and recent
data before filtering on any status.

**10. Money needs its currency.** Multi-currency feeds report in the order's own
currency, often with no FX rate in the payload. Currencies whose units sit ~100x
apart will dominate a naive `SUM`. Filter to one currency or convert explicitly.

---

## The engineering rules

**1. A run that achieved nothing must never log `ok`.** This is the most
expensive lesson in this codebase. A "graceful pause" that logged success once
hid 29 consecutive no-op runs across 13 days, because the health check stayed
green. If a run cannot make progress, log `degraded` and exit non-zero (75 for
a deliberate pause — see [Statuses, exit codes and health](#statuses-exit-codes-and-health)).
A resumable design without this fails silently forever.

**2. Never persist an unproven cursor.** Save a pagination cursor only after a
page actually returns data. A seeded or crafted cursor that turns out to be dead
becomes permanent if you store it first. Add a poison guard: after N consecutive
zero-progress runs, discard the cursor and re-seed.

**3. Name your INSERT columns.** `ALTER TABLE ADD COLUMN` appends physically at
the end of the table, which is *not* where `CREATE TABLE` lists it on a fresh
database. Positional `INSERT ... VALUES (?,?,?)` therefore maps onto different
columns depending on whether the table was migrated or created fresh. Always
`INSERT INTO t (a, b, c) VALUES (?,?,?)`.

**4. Diff history rows before the snapshot upsert.** Change-log tables compare
new values against the stored snapshot, so the diff must run *before* the upsert
overwrites the basis. Reverse the order and the log is silently always empty.

**5. Retry only transient failures.** 429, 500, 502, 503, 504 and explicit
rate-limit codes deserve exponential backoff. A malformed request or a missing
scope is permanent — retrying burns minutes to reach the same error. Keep the
transient set explicit.

**6. SQLite locks the whole database, not a table.** Two writers always contend
however unrelated their tables. Writers get a long busy timeout
(`db.BUSY_TIMEOUT_SECONDS`); readers use `connect_readonly()`, which sets no
timeout *because* the database is in WAL mode, where a reader never blocks on a
writer. `init_db()` sets `journal_mode=WAL` — if you ever remove that, the
read path loses its only protection and MCP queries will stall behind a running
sync. Run writers one at a time.

**7. Paginate; never warn-and-truncate.** If a response can hit a row cap, loop
until exhausted. Code that logs a warning and stores a partial page will quietly
store partial data for months.

**8. Latency is usually per-request, not per-row.** Fetching 100 items often
costs what fetching 1 costs, so page at the maximum the API allows.

---

## Statuses, exit codes and health

Three outcomes, never two. Conflating a deliberate pause with a crash is how a
status ends up red on every run — and a light that is always red hides the
real outage behind it.

| `sync_log.status` | Use it for | Script exit |
|---|---|---|
| `ok` | the run delivered data | 0 |
| `degraded` | a deliberate pause on an upstream fault (5xx window outlasting retries, unpublished report, a rate limit that never cleared) with state checkpointed for the next run — **or** a run that achieved nothing (empty pull) | 75 for a pause |
| `error` | ours: an exception, bad credentials, a schema problem | non-zero (not 75) |

- **Exit 75 means "paused, resume next run"** and only for a script built to
  checkpoint and resume. `pipeline_runner.py` tolerates it only for steps that
  declare `"tolerate_pause": true`; from any other step it is a failure. A
  step timeout (exit 124) is never tolerated — a hang is not a pause.
- **`warehouse_health.py` is ERROR / DEGRADED / WARN, and only ERROR drives its
  exit code.** `degraded` is DEGRADED until the platform has gone
  `escalate_after_days` (default 7) without an `ok` run, then ERROR again:
  classification, not suppression. Measure that clock as days since the last
  `ok`, never as a consecutive-failure count, which an intermittent feed resets
  on every lucky run.
- **`health_alerts.py` notifies on change only** (new, escalated, recovered,
  plus a daily repeat of unfixed ERRORs and a weekly digest of standing DEGRADED). Don't add a code path that
  notifies on standing state.
- **Never alarm on `rows_written` with a floor.** The volume check looks for a
  streak of successful runs that all wrote 0 rows; a fixed minimum both
  false-positives on sparse healthy feeds and misses a broken small one.
- **Health defaults must stay quiet for unconfigured connectors.**
  `only_seen_platforms` skips a declared platform that has never logged a row,
  so a new default must name the `platform` that activates it. Freshness specs
  read the data's own date, not `synced_at`, and never get an `owner_platform`
  whose sync can log `ok` while writing nothing.

Details, config formats and scheduling: [docs/health.md](docs/health.md).

---

## The MCP server

Seven read-only tools: `list_tables`, `run_sql`, `spend_summary`,
`sales_summary`, `top_campaigns`, `product_lookup`, `last_sync_status`. Plus seven OPT-IN Google
Sheets / Apps Script write tools (`register_write_tools`), registered only
when `WAREHOUSE_MCP_ENABLE_WRITES` is exactly `1` at startup — keep that gate
exact-match, keep `google_sheets_script` imported lazily inside it, and keep
the write tools annotated `destructiveHint=True`
(`tests/test_server_write_tools.py` pins all three). For how an assistant should call and
interpret these tools, see [docs/agent-guide.md](docs/agent-guide.md).

Security properties, all deliberate — **do not weaken these without saying so
explicitly in the commit message**:

- The database is opened `mode=ro`. Writes are impossible at the driver level,
  not filtered by keyword matching.
- Remote `run_sql` denies sensitive columns through a SQLite authorizer, so the
  denial happens inside the engine rather than in a query parser you can trick.
- `--http` binds `127.0.0.1` unless `--host` widens it, and warns when widened —
  louder still without TLS, because the bearer token is replayable by anyone who
  can read it. A test greps for a hardcoded wildcard bind; keep it passing.
- `HostGuard` validates Host/Origin itself rather than using the SDK's static
  list (the SDK's DNS-rebinding check is explicitly disabled in favour of it),
  so a changing network address needs no restart. Never add a
  prefix/suffix hostname rule: `<yourhost>.evil.com` is registrable by anyone.
- Order inside `BearerTokenMiddleware`: bearer token first (constant-time
  compare, `401`), then Host (`421`) / Origin (`403`). Keep auth first so
  anonymous probes can't enumerate valid host names by status code. Non-HTTP
  ASGI scopes other than `lifespan` are refused (websockets closed with 1008).
- The happy path of `HostGuard` does no DNS or socket work; re-resolution only
  happens off the event loop after a rejection (10s cooldown, single-flight) or
  when `allowed_hosts.txt` changes. Tests pin this — keep them passing.
- `_REMOTE_DENIED_COLUMNS` ships empty. It is the per-deployment PII list for
  remote `run_sql`; populate it for your schema, don't assume it protects
  anything by default.
- `run_sql` has a wall-clock budget (`RUN_SQL_TIMEOUT_SEC`, 45s) enforced by a
  SQLite progress handler, and a 1000-row cap.

Static bearer auth is **not** OAuth 2.1. It suits loopback, a tunnel, or a small
trusted LAN. Managed or hosted connectors that expect OAuth will not work with
it — front it with an identity-aware proxy rather than hand-rolling an
authorization server.

---

## Adding a connector

Follow an existing standalone sync; they share a shape.

1. Read `docs/` for a platform with similar auth and copy its structure.
2. Own your tables. Join the shared `orders` / `ad_metrics` only if your data is
   genuinely the same grain as what is already there.
3. Create tables and apply migrations idempotently on every run, so a fresh
   clone and an existing database both work.
4. Log to `sync_log` (`db.log_sync(platform, started_at, rows_written,
   status, message)`) with `ok` / `degraded` / `error` and a message naming
   what was actually covered — especially for a partial run. `run_sync.py`
   logs `ok`, `degraded` for an empty pull, and `error` on an exception;
   `last_sync_status` surfaces the latest row per platform, so this is what
   a human sees first. Keep the platform name stable: `warehouse_health.py`
   keys its checks on it, and add the new platform (and its tables) to its
   defaults — see [Statuses, exit codes and health](#statuses-exit-codes-and-health).
   A scheduled report or email that writes no rows logs itself with
   `db.run_logged(platform, main)` (see [docs/health.md](docs/health.md)).
5. Support `--dry-run` (or `--probe`), a date window, and resume.
   Make outbound calls through `warehouse/net.py`: `net.request()` instead of
   a bare `requests.get/post`, or `net.retry_call()` around a client-library
   call that is safe to repeat. A connection reset or a brief 5xx is the
   commonest real failure, and one more attempt nearly always gets through.
6. Write `docs/<platform>.md`: auth steps, retention floor, pagination style,
   rate limits, and every trap you hit. **This is a deliverable, not an
   afterthought** — the next agent has none of your context. Then add the
   tables to [docs/data-dictionary.md](docs/data-dictionary.md), a row to
   README's platform table, and the env vars to `.env.example`. The full list
   is in [docs/maintaining-docs.md](docs/maintaining-docs.md).
7. Add hermetic tests. Parsing, filtering and unit conversion are all testable
   against fixtures with no network.

---

## Working agreements

- **Run `python -m pytest -q` before and after.** It is hermetic and takes
  seconds. CI runs it on Linux, macOS and Windows.
- **Measure; do not assume.** When a number looks wrong, query the database and
  compare against the platform's own UI before changing code. Many "bugs" here
  turn out to be real definitional differences worth documenting instead.
- **No root script writes at import time.** Anything that posts, mutates or
  inserts against a platform lives in a function reached from
  `if __name__ == "__main__":`, behind `--execute`, so `pytest`, an import or
  an agent peeking at the file can never fire it.
  `tests/test_no_import_time_writes.py` enforces this statically.
- **Document as you go.** Follow [The documentation rule](#the-documentation-rule):
  before you finish, run the checks in
  [docs/maintaining-docs.md](docs/maintaining-docs.md) that match your change.
- **Some conventions are enforced by tests, and should stay that way.**
  `tests/test_repo_conventions.py` fails on a positional `INSERT` and on opening
  the warehouse database without a busy timeout; `tests/test_no_import_time_writes.py`
  covers the import-time rule. If you add a convention you expect to survive,
  pin it the same way.
- **Never commit credentials.** `.env` is gitignored; `.env.example` carries key
  names only. CI runs gitleaks over full history and blocks credential-shaped
  paths.
- **Prefer a comment explaining *why* over one restating *what*.** The code
  already says what it does. It cannot say which of three plausible readings of
  an API is correct, or which one already produced a wrong number.
- **State uncertainty.** "Verified live on <date>" and "assumed, not measured"
  are different claims, and a later reader cannot tell them apart. Say which.
