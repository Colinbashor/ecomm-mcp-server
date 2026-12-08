# Amazon Seller (Selling Partner API)

Retail order ground truth (core), plus eight standalone scripts covering FBA
inventory, AWD (bulk-storage) inventory, returns, rank tracking, fees, SKU
economics, sales/traffic, and listing-quality diagnostics — and a manual CSV
importer for Voice of the Customer, which has no API.

This is a separate credential set (`SPAPI_*`) from [Amazon Advertising](amazon-ads.md).
For Brand Analytics (search query performance, market basket, etc.), see
[Amazon Brand Analytics](amazon-brand-analytics.md) — same credentials, but
requires brand registry.

## Scripts

| Script | Type | Covers |
|---|---|---|
| `warehouse/connectors/amazon_orders.py` | core, via `run_sync.py --only amazon_orders` | retail orders into `orders` |
| `amazon_inventory_sync.py` | standalone | FBA inventory snapshots |
| `amazon_awd_sync.py` | standalone | Amazon Warehousing & Distribution (AWD) bulk-storage inventory snapshots |
| `amazon_returns_sync.py` | standalone | customer returns |
| `amazon_rank_sync.py` | standalone | Best-Seller-Rank tracking |
| `amazon_fees_sync.py` | standalone | SP-API fee reports: previews, storage, reimbursements, promotions, fulfilled shipments/MCF |
| `amazon_economics_sync.py` | standalone | Data Kiosk SKU economics — actual fees + net proceeds, vs. the fee-preview estimate |
| `amazon_traffic_sync.py` | standalone | per-ASIN Sales & Traffic: sessions, page views, Buy Box %, units/sales, weekly and monthly grain |
| `amazon_event_pull.py` | standalone | Sales & Traffic for an arbitrary date window (a sale event inside the current week), stored apart from the weekly tables with its own coverage record |
| `amazon_listing_quality_sync.py` | standalone | per-SKU content-quality issues (Listings Items API) — the same checks behind Seller Central's Listing Quality Dashboard |
| `amazon_listing_quality_priority.py` | standalone, reads only | ranks penalized ASINs by volume at risk (units × severity) and writes a quick-wins CSV |
| `amazon_listing_quality_material_fix.py` | standalone, **writes to Amazon with `--execute`** | fills the "missing material" issue (code `18448`) from `catalog_shopify.material` |
| `voc_import.py` | standalone, manual CSV | per-ASIN/SKU Voice of the Customer health |

## Setup

Seller **self-authorization** — no OAuth consent screen:

1. Seller Central → Apps & Services → Develop Apps → your private app →
   **Authorize app** shows the refresh token directly.
2. Fill in `.env`:

   | Variable | Notes |
   |---|---|
   | `SPAPI_CLIENT_ID` / `SPAPI_CLIENT_SECRET` | from the private app |
   | `SPAPI_REFRESH_TOKEN` | from the Authorize app step above |
   | `SPAPI_MARKETPLACE_ID` | required — only `amazon_economics_sync.py` falls back to `ATVPDKIKX0DER` (US) if unset; every other script raises a `KeyError` without it, so set it explicitly |
   | `SPAPI_REGION` | default `NA` |
   | `DATAKIOSK_TIMEOUT_MIN` | optional, how long `amazon_economics_sync.py` waits for a Data Kiosk query (default `150` — these can run 1–2h for a full week) |
   | `SPAPI_SELLER_ID` | only `amazon_listing_quality_sync.py` — Amazon's "Merchant Token", required in the Listings Items URL path (see below) |

Six of the eight extras reuse these same variables — nothing new to
configure. `amazon_listing_quality_sync.py` additionally needs
`SPAPI_SELLER_ID` (Amazon's "Merchant Token"), and it refuses to start
without it. No documented SP-API call returns this value for the account
you're authorized as. One *undocumented* way to recover it: call
`GET /sellers/v1/marketplaceParticipations` and look for an "Amazon.com
Invoicing Shadow Marketplace" entry whose `storeName` looks like
`Invoicing_<accountId>_<sellerId>`. The seller ID is the second
underscore-delimited segment. Amazon doesn't guarantee this behavior, so
test the value before relying on it: a real SKU should return 200 with
issues, and a made-up SKU should return "SKU not found" for that same
account, not an auth error. Once confirmed, save it in `.env`. If you ever
re-authorize under a different seller account, find it again.
`voc_import.py` needs **no credentials at all**: download the export from
Seller Central (Performance → Voice of the Customer), drop it in a local
folder, and import it.

## Usage

```bash
python run_sync.py --only amazon_orders   # core retail orders, last 7 days
python amazon_inventory_sync.py
python amazon_awd_sync.py                           # or --probe / --date YYYY-MM-DD
python amazon_returns_sync.py --start 2026-01-01 --end 2026-01-31   # or no args for the default window
python amazon_rank_sync.py --asins-file asins.txt   # or --asins B0FOO,B0BAR
python amazon_fees_sync.py                          # or --week YYYY-MM-DD
python amazon_fees_sync.py --only fee_preview,storage,reimbursements,promotions,shipments
python amazon_fees_sync.py --week 2026-06-22 --only shipments --no-heal   # just that week, no self-heal
python amazon_fees_sync.py --collect                # poll reports left pending; run last in your weekly job
python amazon_economics_sync.py                     # or --week YYYY-MM-DD / --weeks N to backfill
python amazon_traffic_sync.py                       # or --week / --weeks N / --month YYYY-MM
python amazon_traffic_sync.py --repair               # re-pull only weeks recorded incomplete
python amazon_traffic_sync.py --allow-partial        # exit 0 on a short pull (early-pass schedule)
python amazon_traffic_sync.py --repair --log-as amazon_traffic_repair   # a DAILY repair pass, logged apart from the weekly pull
python amazon_event_pull.py --event-id spring_sale --name "Spring Sale" --start 2026-03-10 --end 2026-03-11
python amazon_listing_quality_sync.py --skus SKU1,SKU2
python amazon_listing_quality_sync.py --skus-file skus.txt
python amazon_listing_quality_sync.py --skus-file skus.txt --limit 100   # smoke test: first 100 SKUs only
python amazon_listing_quality_sync.py --skus-file skus.txt --resume      # finish an interrupted pass (see Notes)
python voc_import.py path/to/export.csv --dry-run   # preview before writing
python voc_import.py path/to/export.csv
python voc_import.py --dir imports/voc               # import every *.csv in a folder
python voc_import.py --date 2025-07-20 imports/voc/export.csv   # force snapshot date
```

## Tables

- `orders` (core, shared across platforms — see the main [README](../README.md#mcp-tools))
- `amazon_inventory`
- `amazon_awd_inventory`
- `amazon_returns`
- `amazon_sales_rank`
- `amazon_fee_preview`, `amazon_fba_storage_fees`, `amazon_fba_reimbursements`,
  `amazon_fba_promotions`, `amazon_fulfilled_shipments`, `amazon_fees_coverage`
- `amazon_economics`
- `amazon_traffic_weekly`, `amazon_traffic_monthly`, `amazon_traffic_daily`,
  `amazon_traffic_monthly_account`, `amazon_traffic_coverage`
- `amazon_event_asin`, `amazon_event_pull`, `dim_event_calendar` — written by
  `amazon_event_pull.py` (see [Event window pulls](#event-window-pulls)).
  `amazon_traffic_daily` is also written by it.
- `amazon_listing_quality` — one row per seller SKU (PK `seller_sku`): `asin`,
  `item_name`, `product_type`, `is_discoverable` / `is_buyable` (0/1, from
  the listing summary's status), `issue_count` and `max_severity`
  (`ERROR`/`WARNING`/`INFO`; NULL means no defects; both leave out
  non-defect code `101265`), `generic_keyword` (backend Search Terms),
  `item_type_keyword`, `synced_at`
- `amazon_listing_quality_issues` — one row per issue (PK `seller_sku`,
  `issue_seq`, where `issue_seq` is 0-based because the same code can appear
  twice on one SKU): `code`, `severity`, `message`, and `attribute_names` /
  `categories` (comma-separated)
- `amazon_voc`

## Notes

- **Open orders are re-read until they settle.** A `Pending` order has no total
  yet (stored as 0) and later becomes `Shipped` or `Canceled`, long after the
  created-date window has moved on. Every `amazon_orders` sync re-reads stored
  orders still `Pending`, `Unshipped`, `PartiallyShipped` or
  `PendingAvailability` from the last 120 days, by order id (50 per call),
  newest first, up to 600 per run so it fits inside getOrders' burst. A larger
  backlog drains over successive runs.

`voc_import.py` uses header-driven column matching (spellings drift between
Seller Central export versions) — a useful template if you need to import
any other Seller-Central-only report that has no API.

`amazon_rank_sync.py` needs to know which ASINs to track — pass `--asins`
(comma-separated) or `--asins-file` (one per line). Omit both and it falls
back to scanning `amazon_fulfilled_shipments` (written by
`amazon_fees_sync.py`'s shipments report) as a proxy "recently sold" list —
a weak fallback, not the intended input, and it produces nothing on a first
run before fees data exists. Pass an explicit ASIN list for anything beyond
a smoke test.

`amazon_inventory`: **don't sum rows naively by SKU.** Amazon aliases FBA
inventory under multiple `fn_sku` values for the same seller SKU (bundle
components, marketplace-specific aliasing), so a plain `SUM(quantity) GROUP
BY seller_sku` can double-count. Check the module docstring in
`amazon_inventory_sync.py` before writing aggregate queries against this
table.

`amazon_inventory_sync.py` pages through the Inventory API with `nextToken`.
A dead token (expired, or already consumed by a request that was retried after
a connection reset) returns HTTP 400 "Next token ..."; a crawl cannot resume
from it, so the sync discards the partial rows and restarts from page 1, up to 3
restarts with a 30s pause. This is safe because the snapshot (one row per date
and SKU) is only written after a crawl completes. If all restarts fail it raises
rather than writing a partial snapshot. HTTP 429 is handled separately by
honoring `Retry-After`.

`amazon_awd_inventory` (Amazon Warehousing & Distribution — a bulk-storage
tier upstream of FBA, only relevant if you use it) is invisible to the FBA
Inventory API entirely, so it's a genuinely separate stock pool, not a
variant of `amazon_inventory`. It needs no new credentials — same `SPAPI_*`
app. **The one thing to get right:** of the four quantities the API returns
per SKU, only `available_distributable` is stock the FBA feed doesn't
already know about; `reserved_distributable` and `replenishment_qty` are
already committed to FBA and typically reappear as one of
`amazon_inventory`'s `inbound_*` columns for the same SKU, so summing them
into an FBA position double-counts real units. Read `amazon_awd.py` (a
shared, read-only reader with exactly one accessor, `available()`, for "how
much extra stock is there") rather than querying `amazon_awd_inventory`
directly — the full reasoning is in both modules' docstrings. Like
`amazon_inventory`, this is current-state-only (no history API), so a
missed day's snapshot is gone permanently; `amazon_awd.note(...)` renders a
one-line status footer distinguishing "no AWD stock" from "never synced" —
always show it alongside any AWD-derived number.

`amazon_economics_sync.py` pulls Data Kiosk's weekly grain, which is aligned
Sun–Sat. A query with a Mon–Sun (or any other) week boundary will silently
return zero rows rather than erroring — if `amazon_economics` looks empty for
a week you expect data for, check the boundary first.

`amazon_traffic_sync.py` **validates that a "DONE" report is actually
complete** before trusting it. A report requested close to the end of a
period can come back HTTP 200/DONE with fewer days than requested, because
Amazon hasn't finished publishing the most recent day(s) yet — a fixed
schedule run right after a period ends is especially exposed to silently
storing a short period as if it were whole. `coverage()` checks two things:
every expected calendar day is present in `salesAndTrafficByDate`, and the
`salesAndTrafficByDate`/`salesAndTrafficByAsin` sections' summed
`orderedProductSales` agree within 2% (`sync_week`/`sync_month` write from
byAsin, so a day-count-only check can miss a byAsin-short period). A short
pull never overwrites a period already stored complete, is recorded in the
new `amazon_traffic_coverage` table, and logs `degraded` rather than `ok` so
monitoring keyed on sync-log status doesn't read it as healthy. Run with
`--repair` on a later pass (after Amazon has had time to catch up) to
re-pull only the recorded-incomplete periods, bounded to 6 attempts per
period so a day Amazon will never actually finish publishing doesn't get
re-requested forever. `--allow-partial` is for the opposite case — an early
pass expected to be short — and exits 0 instead of failing the run.

If you schedule `--repair` DAILY (so a short weekly pull heals before the next
weekly run), pass `--log-as amazon_traffic_repair`. A daily no-op logged under
the default platform would satisfy any health check that reads "the weekly
pull ran recently", hiding a weekly pull that never happened.

The exit code is decided by a small pure function, `exit_code(status, repair,
allow_partial)`: `degraded` (a short pull) exits `0` when either `--repair` or
`--allow-partial` was passed, and `1` otherwise; a real `error` status
(an exception) always exits `1`, in every mode. If you wire this into a
scheduler that treats any nonzero exit as a pipeline-wide failure, a
`--repair` pass that still comes back short (Amazon simply hasn't published
yet, which is already recorded in `amazon_traffic_coverage` and will retry
next run) should not be allowed to fail steps that already succeeded and
don't depend on it — that asymmetry (loud on a plain short pull, quiet on an
expected repair/early-pass one) is the point of `exit_code()` existing as its
own function rather than inline logic in `main()`.

`amazon_fees_sync.py` self-heals its dated reports. Reimbursements,
promotions and fulfilled shipments are requested one Mon-Sun week per run,
so a report that times out in Amazon's queue used to lose its week for
good. Every week-mode request now lands in `amazon_fees_coverage`
(`report`, `week_start` PK; `status` complete / empty / failed / pending,
`rows_written`, `attempts`, `last_error`, `report_id`), and each run first
re-requests weeks in the previous `HEAL_LOOKBACK_WEEKS` (6) whose last
attempt **failed** or is **pending**, up to `MAX_HEAL_ATTEMPTS` (4) each. The heal keys on what was
asked, never on missing data rows: a quiet week legitimately returns
nothing (`empty`) and is not re-asked. Weeks with no coverage row, i.e.
from before the table existed, are not healed. Data rows and their
coverage row commit in one transaction, and one week failing never stops
the others. The poll budget per report is 60 minutes
(`AMAZON_FEES_REPORT_TIMEOUT_MIN` overrides) — the flat-file queue can run
well past 20 minutes when congested. `--no-heal` requests only the target
week (manual backfills).

Two `degraded` causes are not lost data (*assumed from the upstream
deployment's report history, not re-verified here*):

- **A slow report is still being built.** Amazon builds one
  fulfilled-shipments report at a time per seller, and another app on the
  same account requesting it queues ahead of you. Requesting again only
  queues a duplicate. So a report that outlives the poll budget is recorded
  `pending` with its `report_id`, and the next attempt (the heal, or
  `--collect`) **polls that id** instead of creating a new request. If the
  pending report ended FATAL, the week is requested afresh.
  `--collect` polls pending ids only (up to `AMAZON_FEES_COLLECT_WAIT_MIN`,
  default 15, each), makes no API call and writes no `sync_log` row when
  nothing is pending, and logs `degraded` (exit 0) if a report is still
  queued. Run it at the end of your weekly job to pick up a slow report the
  same day.
- **Reimbursements FATAL.** Amazon can refuse (FATAL, no error document) a
  reimbursements request whose start DATE matches a report it built for the
  account a few hours earlier. A request starting one day earlier succeeds,
  so on a FATAL the run retries once from the day before and keeps only the
  rows whose `approval-date` falls inside the week (rows with no date are
  kept; a missing `approval-date` column raises rather than storing the
  wider window). Other reports are not widened.

Run behaviour of `amazon_fees_sync.py`, for schedulers and anyone reading
`sync_log` (platform `amazon_fees`):

- `--week` must be a Monday (anything else exits with "Report weeks start
  on Monday."); without it the target is the prior complete Mon-Sun week.
  An unknown `--only` name exits before any request.
- Heal weeks are requested **before** the target week, oldest first, each
  with its own 60-minute poll budget. On a congested day a run with several
  failed weeks across three week-mode reports can take hours; use
  `--no-heal` when you need one week quickly.
- A heal attempt that fails again counts as a failed report exactly like the
  target week: it is listed in the `sync_log` message, and keeps the run
  `degraded` until it succeeds or uses up its 4 attempts. After that the
  week stays `failed` in `amazon_fees_coverage` and is no longer asked — query
  `status = 'failed' AND attempts >= 4` to find weeks that need a manual
  `--week ... --no-heal` re-pull.
- `attempts` counts every request for a (report, week), successful ones
  included, and `status` / `last_error` always reflect the latest try.
- `fee_preview` and `storage` are not week-mode (a snapshot, and a
  month-by-month walk back up to three months) and have no coverage rows.
- Status: `ok` with no failures; `degraded` when some report failed but rows
  were written; `error` when something failed and nothing was written. Only
  `error` exits 1 — `degraded` exits 0, so read `sync_log` for partial
  failures.

`amazon_fulfilled_shipments` (written by `amazon_fees_sync.py`) carries
`sales_channel` and `shopify_order_name` columns, letting you join Amazon's
Multi-Channel Fulfillment (MCF) shipments back to the Shopify order they
fulfilled — useful for tracing an order that shipped from FBA inventory but
sold on your own site.

`amazon_listing_quality_sync.py` has no catalog table to source an
active-SKU list from — pass `--skus`/`--skus-file` explicitly, same pattern
as `amazon_rank_sync.py`'s `--asins`/`--asins-file` (and the same weak
fallback to `amazon_fulfilled_shipments` if you pass neither). It's keyed by
**seller SKU**, not ASIN: an FBA and a non-FBA (MFN) offer of the same
product are separate SKUs that can carry different issues, so if you join
this to ASIN-grain sales/traffic data, pick one representative SKU per ASIN
first (e.g. worst severity, then most issues) or you'll double-count that
ASIN's demand. Issue code `101265` ("switch this SKU to FBA") is excluded
from `issue_count`/`max_severity` — it's a merchandising nudge, not a
content defect — but it's kept in `amazon_listing_quality_issues` so nothing
observed is silently dropped. There's no bulk report for this data, so it's
a synchronous per-SKU call; the endpoint rate-limits at 5 req/sec, which this
script paces itself under. Pass `--resume` to finish an interrupted full
pass without redoing SKUs already written. It isn't the default, because a
normal run should re-diagnose every SKU (issues, and the search terms below,
can change between runs). **Watch out:** `--resume` doesn't know which run
wrote a row. It skips *every* SKU that already has a row in
`amazon_listing_quality`, from any earlier run. So once one full pass has
finished, `--resume` skips everything on your list. Only use it right after
an interrupted run. The script prints how many SKUs it skipped and how many
remain.

Each diagnosed SKU is a snapshot of the latest result. Its rows in
`amazon_listing_quality_issues` are deleted and rewritten every time, so a
fixed issue drops out. A SKU you remove from your list is never deleted,
though; its old row stays with an older `synced_at`. Filter on `synced_at`
if you only want the current pass.

A SKU that returns 404 (delisted since you built your list), or any other
non-200 response, counts as failed. The run then logs `degraded` in
`sync_log` (platform `amazon_listing_quality`) and prints the first 10
failures. If no SKU was written, it logs `error` and exits 1. If there are
no target SKUs at all (no flags and nothing in the fallback table), it logs
`error` and exits with a message. On an older `warehouse.db`, the two
search-term columns are added automatically with `ALTER TABLE` on the next
run; you don't need to drop anything.

The same GET also captures `generic_keyword` — the real, otherwise-invisible
backend "Search Terms" field from Seller Central's edit-listing page (no
separate API or report exposes it) — plus `item_type_keyword` (Amazon's own
category classifier), at no extra API cost. A NULL here means the field is
genuinely empty on that listing, a real content gap worth surfacing.

### Event window pulls

`amazon_traffic_sync.py` only pulls whole Mon–Sun weeks, so a sale event that
falls inside the **current** week is invisible until the week closes.
`amazon_event_pull.py` pulls an arbitrary `--start`/`--end` window directly
and stores it **apart from the weekly tables** (and their coverage table), so
a partial week can never be mistaken for a finished one. It reuses
`amazon_traffic_sync`'s report request/poll/download helpers and `coverage()`
validation, so it needs the same SP-API credentials (`SPAPI_CLIENT_ID`,
`SPAPI_CLIENT_SECRET`, `SPAPI_REFRESH_TOKEN`, optional `SPAPI_REGION`) and
Sales & Traffic report access. `SPAPI_MARKETPLACE_ID` is also required: the
startup check doesn't test for it, so if it's unset the report request fails
with a `KeyError`.

```bash
python amazon_event_pull.py --event-id spring_sale_2026 --name "Spring Sale" --start 2026-03-10 --end 2026-03-11
```

| Flag | Default | Meaning |
|---|---|---|
| `--event-id` | required | Stable key; re-running with the same id **replaces** that event's rows |
| `--name` | required | Human label stored in `dim_event_calendar.event_name` |
| `--start` / `--end` | required | Inclusive `YYYY-MM-DD` window |
| `--channel` | `amazon` | Stored in `dim_event_calendar.channel` |
| `--pad-days` | `1` | Extra pre-event days of account-daily totals stored as a baseline |
| `--notes` | empty | Free text for `dim_event_calendar.notes` (defaults to the completeness note) |

Two reports are requested concurrently: the event window alone (per-ASIN
totals aggregate the whole requested range, so they must never include the
baseline pad) and, when `--pad-days` > 0, a padded window used only for the
daily rows.

Tables written (all in one transaction):

- `amazon_event_asin` — PK (`event_id`, `asin`): `parent_asin`, `sessions`,
  `page_views`, `buy_box_pct`, `units_ordered`, `ordered_sales`, `range_start`,
  `range_end`, `synced_at`. Totals over the event window only.
- `amazon_traffic_daily` — account daily totals for `[start − pad, end]`, the
  same rows the weekly pull writes (the next weekly pull overwrites them
  identically).
- `amazon_event_pull` — what was **asked** and what Amazon **returned**:
  `days_expected`, `days_returned`, `missing_days`, `bydate_sales`,
  `byasin_sales`, `sections_gap`, `is_complete` (0/1), `note`. As with the
  weekly coverage table, recorded intent — not absence of rows — is the
  completeness marker.
- `dim_event_calendar` — one row per event (`event_type='platform'`,
  `mechanic='deal'`) so event windows can be joined to any channel's data.

Completeness and exit codes: the same two checks as the weekly pull apply
(every day present; byDate vs byAsin sales within 2%). A complete pull with
data logs `ok` and exits `0`; a short pull logs `degraded` (sync log platform
`amazon_event`) and exits `1`. A pull that passes both checks but returned
zero ASIN rows and zero daily rows also logs `degraded`, yet exits `0`. If a
report request itself fails, the script raises before anything is logged, so
that case shows only as a traceback and a non-zero exit, with no `sync_log` row. Amazon publishes the latest day late, so a pull
made while the event is still current is often short and the final day may
restate upward — re-run until `is_complete = 1`. The weekly pull after the
week closes is authoritative.

## Tests

`tests/test_amazon_inventory_sync.py` (field mapping, `nextToken` read from
the top level, 429 retried, a hard error raising, and the expired-`nextToken`
restart: crawl restarted from page 1 with partial rows discarded, restarts
bounded, any other 400 still failing on the first attempt),
`tests/test_amazon_event_pull.py` (row shaping with missing report sections,
event tables written without touching the weekly coverage table, an
incomplete window recorded rather than hidden, a re-run with the same
`--event-id` replacing its rows), `tests/test_amazon_awd_sync.py`,
`tests/test_amazon_awd.py`, `tests/test_amazon_returns_sync.py`,
`tests/test_amazon_rank_sync.py`, `tests/test_amazon_fees_sync.py`,
`tests/test_amazon_economics_sync.py`, `tests/test_amazon_traffic_sync.py`,
`tests/test_amazon_listing_quality_sync.py`,
`tests/test_amazon_listing_quality_fixes.py` (the material parser, the SKU
join with suffix stripping and archived duplicates ignored, the priority
ranking and fixability labels, a blank rather than zero conversion rate, and
the dry-run default), `tests/test_voc_import.py`, and
`tests/test_order_refresh.py` (retail orders still open are re-read by id; the
Shopify half is listed in [shopify.md](shopify.md#tests))

### Listing-quality triage and the material fix

`amazon_listing_quality_priority.py` reads `amazon_listing_quality`,
`amazon_listing_quality_issues` and `amazon_traffic_weekly` and writes two
CSVs (`--out-dir`, default the current directory): every penalized ASIN ranked
by `max(units, units in the prior window) × severity`, and a quick-wins cut
(two issues or fewer, above the median volume, not suppressed). It rolls up to
ASIN first, picking each ASIN's worst offer, so an FBA and an MFN SKU of one
product are not counted twice. Set `AMAZON_MIRROR_SKU_PREFIX` if some SKUs
mirror a primary offer; the primary then always represents the ASIN. The
`api_fixable` column is a triage hint from the issue codes, not a tested claim.

`amazon_listing_quality_material_fix.py` is a **dry run by default**: it writes
`amazon_listing_quality_material_fix_review.csv` and calls nothing. `--execute`
PATCHes `/attributes/material` for each SKU, so try `--execute --limit 1`,
confirm with `amazon_listing_quality_sync.py`, then run the rest. It needs
`catalog_sync.py` data. Traps:

- Your store's material field is usually a composition string
  (`95% Polyester, 5% Elastane`); Amazon wants a material name. The script
  submits only the highest-percentage component, mapped through a small
  synonym table. A word not in the table is **dropped, not guessed**: a wrong
  enum value fails the PATCH, and a skipped SKU is cheaper than a wrong one.
- `catalog_shopify.sku` is not unique. Archived duplicates are ignored, or a
  stale duplicate's value could be pushed.
- If your Amazon SKUs carry fulfilment suffixes the store SKU lacks, list them
  in `AMAZON_SKU_SUFFIXES` (e.g. `-FBA,-FBM`); the default strips nothing.
- A `--execute` run logs `amazon_listing_material_fix` to `sync_log`.
