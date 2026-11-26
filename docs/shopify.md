# Shopify

Order ground truth (core), plus a standalone connector for the customer
dimension: account state, tags, marketing-consent, and metafields.

## Scripts

| Script | Type | Covers |
|---|---|---|
| `warehouse/connectors/shopify.py` | core, via `run_sync.py --only shopify` | orders into `orders` |
| `shopify_bulk_backfill.py` | standalone, one-off | order **history** into the same `orders` rows and side tables as the core connector, one Bulk Operations query per month (see [Order-history backfill](#order-history-backfill)) |
| `shopify_customers_sync.py` | standalone | current customer state + change-log of tag/state transitions over time |

## Setup

1. Create a Dev Dashboard app (dev.shopify.com) with Admin API scopes
   `read_orders` **and** `read_all_orders` (without the latter, only the last
   60 days are visible). Install it on the store.
2. Fill in `.env`:

   | Variable | Notes |
   |---|---|
   | `SHOPIFY_SHOP` | the original `*.myshopify.com` slug, not the custom domain |
   | `SHOPIFY_CLIENT_ID` / `SHOPIFY_CLIENT_SECRET` | from the Dev Dashboard app; used for the non-interactive client-credentials grant the connector performs itself |
   | `SHOPIFY_ADMIN_TOKEN` | only for legacy pre-2026 static `shpat_` tokens. If set, it takes precedence over the client-credentials grant |
   | `SHOPIFY_CAPTURE_CUSTOMER` | optional tri-state override of the `read_customers` scope check (see below) |

   `run_sync.py` treats Shopify as configured when either
   `SHOPIFY_CLIENT_SECRET` or `SHOPIFY_ADMIN_TOKEN` is set, and prints
   `SKIPPED` otherwise.

**`SHOPIFY_CAPTURE_CUSTOMER` in detail.** Both scripts ask one function,
`customer_capture_enabled()`, whether the app holds `read_customers`:

| Value | Effect |
|---|---|
| unset / empty | Auto-probe `access_scopes.json`. The result is cached for 6 hours, and any error counts as "not granted", so the probe can never break the order sync. |
| `0`, `false`, `no`, `off` | Forced off. The core sync skips `shopify_order_customers`, and **`shopify_customers_sync.py` refuses to run** ("read_customers is not granted"). |
| any other non-empty value (e.g. `1`) | Forced on, with no probe. The core sync requests `customer { id }`, and `shopify_customers_sync.py` skips its own scope check. |

Because of the auto-probe, customer-id capture on orders switches itself on
the first time the app is released and reinstalled with `read_customers`. No
config change is needed.

For `shopify_customers_sync.py`, additionally add the **`read_customers`**
Admin API scope to the same app (a Shopify-side config change, not an env
var), release a new version, and reinstall the app.

## Usage

```bash
python run_sync.py --only shopify     # core orders: today and the 7 days before it (8 calendar days, inclusive)
python run_sync.py --only shopify --start 2026-01-01 --end 2026-01-31   # explicit window (a few weeks)
python shopify_bulk_backfill.py --status             # history backfill progress, no API calls
python shopify_bulk_backfill.py --dry-run --months 1 # crawl + parse the newest month, write nothing
python shopify_bulk_backfill.py                      # store's first order -> today, resumable
python shopify_customers_sync.py --probe     # cheap scope/permission check — run this first
python shopify_customers_sync.py --dry-run   # full crawl + parse, no customer data written
python shopify_customers_sync.py --since 2026-01-01
python shopify_customers_sync.py --days 3    # same idea, as a rolling window — pair with a scheduler
python shopify_customers_sync.py             # full crawl, all customers
```

Start with `--probe` on a new store. It confirms the `read_customers` scope
and fetches a 3-customer sample before you kick off a full crawl, and it
writes nothing.

`--dry-run` is **not** a cheap preview. It still needs the scope, submits a
full bulk job, and creates the customer tables if they're missing. It may
also write a `sync_log` row if the crawl returns nothing or errors. What it
skips is writing customer rows.

`--since YYYY-MM-DD` filters on the customer's `updated_at`. `--days N` is
the same filter as a rolling window, and is ignored when `--since` is given.

## Tables

- `orders` (core, shared across platforms — see the main [README](../README.md#mcp-tools))
- `shopify_order_discounts` (one row per order × SKU × discount kind × code,
  written as a side effect of `warehouse/connectors/shopify.py`'s `sync()`)
- `shopify_order_customers` (order → Shopify customer id, also a `sync()`
  side effect). This is populated **only when the app holds
  `read_customers`** (or `SHOPIFY_CAPTURE_CUSTOMER` forces it on). Without
  the scope the field isn't requested at all, and the table stays empty.
- `shopify_order_tags` (one row per order × tag, also a `sync()` side
  effect) and `shopify_order_tag_coverage` (one row per order whose tags were
  READ, with `tag_count`, 0 for an untagged order). `tags` needs only
  `read_orders`, so it is always requested. See "Order tags" below.
- `shopify_customers`, `shopify_customer_metafields`,
  `shopify_customer_flag_history` (customer dimension, created by
  `shopify_customers_sync.py`'s own `ensure_schema()` rather than
  `schema.sql`)
- `shopify_bulk_backfill_state` (one row per month window the history
  backfill asked for, created by `shopify_bulk_backfill.py` itself; see
  [Order-history backfill](#order-history-backfill))

### What lands in `orders` (platform = `shopify`)

- **Grain:** one row per order + SKU. Duplicate-SKU line items within an
  order are summed. `order_id` is the human-facing order name (e.g.
  `#4519001`).
- **Line totals exclude shipping and tax**, so the sum will run a few
  percent below Shopify's own "total sales" figure.
- **Only the first 50 line items** of each order are fetched
  (`lineItems(first: 50)`). Larger orders are silently truncated. The
  history backfill has no such cap (bulk queries take no `first:`).
- **No status filter.** The query filters only on `created_at`, so every
  financial status lands (paid, pending, refunded, voided, and so on),
  including cancelled orders. `status` holds `displayFinancialStatus`.
  Refunds are **not** netted out of `total`, so filter on `status` yourself.
- **Statuses stay current.** A refund or cancellation usually lands days after
  the order, outside the created-date window, so every sync also re-reads
  orders *updated* since the window start (at most 7 days back) that were
  created before it. To repair older history once, run a longer window, e.g.
  `run_sync.py --only shopify --days 90`: that re-reads every order created in
  those 90 days with its current status. For months or years, use
  `shopify_bulk_backfill.py`, which does the same per month.
- **Dates are UTC.** The window is `T00:00:00Z`–`T23:59:59Z`, and
  `order_date` is the first 10 characters of `createdAt`. That is the UTC
  calendar date, not the store's local date, so orders near midnight can land
  on the neighbouring day compared with Shopify's own reports.
- `source` holds Shopify's `sourceName` (e.g. `web`, `pos`, or an app's
  channel id).
- `original_total` is `originalTotalSet`, the line value before
  code/automatic/manual discounts, at the variant's listed price. See the
  discount note below.

## Notes

**`orders.total` is not net of discounts.** Shopify's `discountedTotalSet`
excludes several discount-allocation methods (`code/EACH/ENTITLED`,
`code/ACROSS/ALL`, `manual/ACROSS/ALL`), so summing `orders.total` alone
overstates realized revenue whenever any of those discount types are in
play. To get a true net figure, subtract `shopify_order_discounts.amount`
**joined per order + SKU**: `total - SUM(shopify_order_discounts.amount)`.

Caution before relying on that formula. The connector docstring also says
that `manual/ACROSS/EXPLICIT` and `automatic/EACH/ENTITLED` allocations *are*
already reflected in `total`, and every allocation (those included) is
written to `shopify_order_discounts`. Taken literally, subtracting all of
them would double-count those two types. Filtering the subtraction to the
unreflected `allocation_method`/`target_selection` combinations, or
computing `original_total - SUM(amount)`, avoids that. Check against a few
real orders in Shopify admin before you pick one. Promo-code discounts and
price markdowns are two distinct mechanisms with different visibility here
— see `warehouse/connectors/shopify.py`'s module docstring for the full
breakdown before building a revenue report on this table.

`shopify_customers_sync.py` deliberately never stores email, name, phone, or
address — see the module docstring for why.

`shopify_customers_sync.py` uses Shopify's Bulk Operations API, which only
allows **one bulk query per app at a time**. If another bulk query is
already running on the same app (for example, one left over from a killed
run), the script does not cancel it. It **waits for that job to finish**,
then resubmits its own. If the other job ends `FAILED` or `CANCELED`, this
run errors out. While polling, the script tracks **its own** operation by id.
Shopify's `currentBulkOperation` only returns the app's most recent job, so
if another job starts on the same app mid-run, the script looks its own job
up with `node(id:)` instead of waiting for a job that isn't its own. Polling
gives up with a `RuntimeError` after `POLL_MAX_MIN` (120) minutes. The bulk
query itself has no pagination: results stream
back as JSONL, are regrouped by `__parentId`, and batches are only cut at a
root-line boundary.

**How the change log works.** Before `store_customers()` overwrites the
`shopify_customers` snapshot, `record_flag_changes()` compares each incoming
customer's `tags`/`state` against **that customer's previous snapshot row**.
It adds a row to `shopify_customer_flag_history` only when something
changed, or as a baseline the first time a customer is seen. The history
table is keyed on `(customer_id, observed_date)`, so two runs on the same
day leave one row per customer for that day, holding the later values. The
diff has to run before the snapshot upsert. Keep that ordering if you extend
the script, and see the module docstring for adding more tracked
attributes.

### Order tags

Shopify order tags are the merchant's own labels (gift, influencer,
wholesale, test, resend, claim, ...) and are often the only way to segment or
exclude orders.

- **Replace semantics.** Each fetch rewrites the order's whole tag set
  (`db.replace_shopify_order_tags()`: delete the batch's orders' rows, insert
  the current tags, upsert coverage, in ONE transaction), so a tag removed in
  Shopify disappears on the next fetch.
- **Coverage tells "untagged" from "never read".** An untagged order has no
  `shopify_order_tags` rows but does get a coverage row with `tag_count = 0`.
  An order with NO coverage row has unknown tags (it was last synced before
  tag capture was deployed), so an exclusion like "drop orders tagged
  `test`" is only complete for orders that have a coverage row. Derive that
  floor from the table; don't hardcode a date.
- **Late tags need a re-pull.** An order is only re-fetched while its
  `created_at` is inside a sync window, so tags added days later (claims,
  resends) are not seen until a wider re-sync.
- `tag` is `COLLATE NOCASE` (Shopify tags are case-insensitive) and
  duplicates are dropped ignoring case, keeping the first spelling. A
  comma-joined string payload (the REST/CSV form) is split too.
- Orders that share a display name in one batch get the union of their tags.
- If an order payload has no `tags` key at all, nothing is recorded (that is
  "not read", not "untagged").
- No `customAttributes` / note attributes are stored — they carry visitor and
  session ids.

To backfill tags for older orders, re-run the core sync over a wider window
(`python run_sync.py --only shopify --days N`), or for long ranges run
`shopify_bulk_backfill.py`. Both rewrite the `orders` rows too, with each
order's current status.

## Order-history backfill

`shopify_bulk_backfill.py` fills Shopify history from the store's first order
(or `--start`) to today. The core sync pages the regular GraphQL API, which
suits a few days. A multi-year history would be millions of rate-limited page
requests, held in memory until the first write. The backfill submits **one
Bulk Operations query per calendar month** instead. Shopify builds the result
server-side, and the script downloads one JSONL file per month and upserts it.

**Same rows as the core connector.** Rows are built by the connector's own
helpers from the same fields, so a backfilled month is indistinguishable from
one `run_sync.py` wrote: `orders` (platform `shopify`), `shopify_order_discounts`,
`shopify_order_tags` + `shopify_order_tag_coverage`, and `shopify_order_customers`
when the app holds `read_customers`. `tests/test_shopify_bulk_backfill.py`
pins the bulk query's line-item fields to the connector's, and runs one set of
orders through both paths, expecting identical rows. Two differences, both
deliberate:

- Every line item is read. Bulk queries take no `first:` argument, so the
  core sync's 50-per-order cap doesn't apply.
- A crawl restates each order in its month with its **current** status and
  tags, so it doubles as a one-off repair for refunds and cancellations that
  landed after the core sync last saw an order.

| Flag | Meaning |
|---|---|
| `--start` / `--end` | Day range (UTC days, same bounds as the core sync). Default: the store's first order through today; `--end` is capped at today |
| `--months N` | Crawl at most N months this run |
| `--oldest-first` | Default is newest month first |
| `--dry-run` | Submit, download and parse, but write nothing: no rows, no state, no `sync_log` row, and no database file if none exists. Still needs the API, so pair it with `--months 1` |
| `--status` | Progress from the state table. No API calls |
| `--redo` | Re-crawl every month, ignoring state (rarely what you want; see below) |
| `--skip-scope-check` | Override the `read_all_orders` refusal below |

**`read_all_orders` is checked first.** Without it the Admin API shows only
the last 60 days, and an older month comes back **empty**, not refused. That
would record history as "0 orders" and look like success. So the script reads
the token's scopes from `access_scopes.json` before crawling. If the list is
readable and lacks `read_all_orders`, it refuses any window older than 60
days, and also refuses an auto-detected start, since that lookup can't see
past 60 days either. If the list can't be read, it warns and continues.
That Shopify lists `read_all_orders` there is an assumption, not measured
here; `--skip-scope-check` overrides a refusal you know to be wrong.

**Resume.** `shopify_bulk_backfill_state` records every month window that was
**asked**, with what it returned (including 0 orders) and the fields version
that crawled it. A window is recorded only after its rows are committed. A
window counts as done when a recorded window covers it entirely, at the
current fields version or newer. So:

- kill it at any point and re-run: finished months are skipped;
- the current month, recorded only up to the day it ran, is crawled again on
  a later run instead of counting as done;
- when the bulk query gains a field that history needs, bump
  `BASE_FIELDS_VERSION`, and a **plain** re-run re-crawls the older months,
  resumably. `--redo` restarts from scratch on every crash, so prefer the bump.

The version comes from what the run can deliver, not a constant. The customer
id needs `read_customers`; stamping months with the customer version before
the scope exists would mark them done without the ids. One scope probe per run
decides both the query and the stamp. So granting `read_customers` later makes
the next plain run re-crawl history to fill the ids in, and nothing re-crawls
before then.

**Statuses** (`sync_log` platform `shopify_bulk_backfill`):

| Status | When | Exit |
|---|---|---|
| `ok` | months crawled and at least one returned orders (empty months are named in the message) | 0 |
| `degraded` | paused on an upstream fault: a 5xx or transport error outlasting retries, a bulk op Shopify failed (`INTERNAL_SERVER_ERROR`, `TIMEOUT`), or one still running after `POLL_MAX_MIN` (120) minutes. Finished months are kept. Also: every month crawled came back empty | 75 |
| `error` | ours: credentials, `ACCESS_DENIED`, a GraphQL error, a cancelled op, a damaged export | 1 |

A run with nothing left to crawl writes no `sync_log` row, since it asked
nothing. The backfill is a one-off, so it is deliberately absent from
`warehouse_health.py`'s cadence defaults. If you schedule it anyway, give its
pipeline step `"tolerate_pause": true`.

**Sharing the bulk slot.** This API version runs one bulk query per app at a
time, and `shopify_customers_sync.py` uses the same app. Whichever starts
second waits for the other's op to finish, then submits its own. Each tracks
its own op by id, so neither mistakes the other's result for its own. A month
can take minutes on a large store, and years of history can take hours, so
run it detached.

**Memory.** One month's export is held in memory while it is regrouped,
because line items arrive as separate JSONL lines pointing at their order.
Monthly windows bound that.

## Tests

- `tests/test_shopify_connector.py` covers the core connector's `_post()`
  HTTP layer: retries, throttling, and error handling. It does not yet
  cover row building (`_order_rows`, `_discount_rows`) or
  `customer_capture_enabled()`.
- `tests/test_shopify_order_tags.py` covers `_tag_row()` parsing, that the
  query requests `tags` with or without the customer scope (and never
  `customAttributes`), replace semantics, measured zeros vs no coverage row,
  case-insensitive matching, the shared-name union, named-column inserts on a
  scrambled table, and an end-to-end `sync()` run.
- `tests/test_order_refresh.py` covers the second pass that re-reads orders
  *updated* since the window start but *created* before it: the cutoff is the
  window start capped at the lookback, the pass excludes what the created pass
  already read, and a refund on an older order lands. It also covers the
  Amazon retail-order re-read ([amazon-seller.md](amazon-seller.md#tests)).
- `tests/test_shopify_bulk_backfill.py` covers the history backfill: the
  bulk query's fields against the connector's, identical rows from the bulk
  parse and from `sync()` for the same orders, JSONL regrouping (customer
  split onto its own line, guest vs not-requested, untagged vs not-read,
  orphan lines), month windows, resume state (including the partial current
  month and the fields version), the `read_all_orders` refusal, the bulk
  submit/poll flow (slot contention, finding our op by id, pause vs error),
  the download retry, and `main()` end to end: ok, pause and resume,
  error, all-empty, dry run, `--status` without API calls, and the re-crawl
  that granting `read_customers` triggers.
- `tests/test_shopify_customers_sync.py` covers schema, the no-PII
  guarantees, JSONL parsing and batching, `record_flag_changes()`, storage,
  env/scope checks, and the bulk submit/poll flow (including finding our own
  bulk op by id when another job on the same app has displaced
  `currentBulkOperation`).
