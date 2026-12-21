# Amazon Advertising

Campaign-level spend/clicks/conversions (core), the account's change history
and daily structure snapshots, plus a standalone script for the grains the
campaign-level connector can't reach: per-ASIN advertised-product performance,
keyword/target-level performance, and customer search-term performance
(Sponsored Products).

For Amazon **retail orders / SP-API** (a separate credential set), see
[Amazon Seller](amazon-seller.md). For **Brand Analytics**, see
[Amazon Brand Analytics](amazon-brand-analytics.md). For shopper-level
questions (overlap, reach, new-to-brand by campaign) on the same credentials,
see [Amazon Marketing Cloud](amazon-marketing-cloud.md).

## Scripts

| Script | Type | Covers |
|---|---|---|
| `warehouse/connectors/amazon_ads.py` | core, via `run_sync.py --only amazon` | daily campaign spend/clicks/impressions/conversions/revenue into `ad_metrics` |
| `amazon_ads_detail_sync.py` | standalone | per-ASIN advertised-product performance, keyword/target-level performance, search-term performance |
| `amazon_ads_history_sync.py` | standalone, read-only | the account's change history (`POST /history`): every bid, budget, placement-adjustment, state and creation event, 90 days back, deduplicated — see [Change history](#change-history) |
| `amazon_ads_structure_sync.py` | standalone, read-only | daily snapshot of SP/SB/SD campaigns, ad groups, keywords/targets, negatives, portfolios, budget rules, and Amazon's own budget and bid recommendations — see [Structure snapshots](#structure-snapshots) |
| `amazon_ads_mutate.py` | **WRITE-capable**, dry run by default | Sponsored Products keyword/target bid changes and ad-group negative keywords from a plan CSV, with undo files, revert and a read-only drift check — see [Writes](#writes) |

## Setup

1. In the Advanced Tools Center, make sure your LWA app has the Ads API
   scope **assigned** (approval can take ~72h).
2. Run the two-step auth helper:

   ```bash
   python amazon_auth.py --url                     # prints a consent URL
   python amazon_auth.py PASTE_THE_CODE_HERE        # exchanges the code it redirects you to
   ```

   This fills `AMAZON_ADS_REFRESH_TOKEN` and `AMAZON_ADS_PROFILE_ID` for you.
   Only **one** advertising profile is synced: if the login can see several
   (multiple marketplaces/accounts), the helper writes the **first** one to
   `.env` and just prints the rest — swap `AMAZON_ADS_PROFILE_ID` by hand to
   sync a different one.
   Already have a refresh token but need the profile ID (new marketplace,
   lost the value)? `python amazon_auth.py --profiles` looks it up without
   a fresh consent round-trip.
3. Fill in the rest of `.env`:

   | Variable | Notes |
   |---|---|
   | `AMAZON_ADS_CLIENT_ID` / `AMAZON_ADS_CLIENT_SECRET` | from the LWA app |
   | `AMAZON_ADS_REGION` | `NA`, `EU`, or `FE`, uppercase (default `NA`; the connectors look it up case-sensitively) — picks the Ads API host for both the auth helper and the report pulls |
   | `AMAZON_ADS_REDIRECT_URI` | must byte-match an Allowed Return URL on the security profile — trailing slash matters. The helper falls back to `https://localhost` only when the variable is **absent**; `.env.example` ships it as an empty `AMAZON_ADS_REDIRECT_URI=` line, which loads as an empty string, so fill it in (e.g. `https://localhost`) rather than leaving it blank |
   | `AMAZON_ADS_REPORT_TIMEOUT_MIN` | optional, how long to wait for an async report before giving up (default `60`) |

`amazon_ads_detail_sync.py` reuses these same variables — nothing new to
configure.

## Usage

```bash
python run_sync.py --only amazon          # core campaign metrics, --days 7 back from today
python amazon_ads_detail_sync.py          # ASIN/keyword/search-term detail, --days 3 back from today
python amazon_ads_detail_sync.py --days 30
python amazon_ads_detail_sync.py --start 2026-01-01 --end 2026-01-31

python amazon_ads_history_sync.py --probe          # token + one request; writes nothing
python amazon_ads_history_sync.py                  # last 3 days (nightly)
python amazon_ads_history_sync.py --days 89 --resume   # backfill to the 90-day floor, restartable

python amazon_ads_structure_sync.py --probe        # token + one list call; writes nothing
python amazon_ads_structure_sync.py                # today's snapshot: structure, budget recs, bid recs
python amazon_ads_structure_sync.py --only structure
```

| Script | Flag | Default | Meaning |
|---|---|---|---|
| `amazon_ads_history_sync.py` | `--days N` | 3 | window ending now; capped at 89 (the floor is 90 and moves while the run lasts) |
| | `--resume` | off | skip (slice, event type, campaign batch) rows coverage marks `complete` / `duplicate_of_keyword`; `error` rows are retried |
| | `--probe` | off | token, campaign count, one request; writes nothing, logs nothing |
| `amazon_ads_structure_sync.py` | `--only` | all | comma list of `structure`, `budget_recs`, `bid_recs`. The two rec parts read today's structure rows, so run `structure` first on a new day |
| | `--probe` | off | token and one portfolio list call; writes nothing |

Both windows are `[end - days, end]` **inclusive**, and `--end` defaults to
**today** (a partial day). So the detail default `--days 3` covers 4 calendar
dates, and `run_sync.py`'s default `--days 7` covers 8. `--start` overrides
`--days` when given.

Both the detail script and the core connector split long windows into ≤31-day
report requests (Amazon's per-report limit; a longer request is a 400). Before
2026-12 the core connector did not, so a weekly `--days 35` re-pull failed.
SP reports reach back ~95 days, SB 60 (*verified 2026-12-17*).

## Tables

- `amazon_ads_history_events` / `amazon_ads_history_coverage` and the eight
  `amazon_ads_*_snapshot` tables: see [Change history](#change-history) and
  [Structure snapshots](#structure-snapshots).
- `ad_metrics` (core, shared across platforms — see the main [README](../README.md#mcp-tools)).
  Amazon rows have `platform = 'amazon'`, `account_id` = `AMAZON_ADS_PROFILE_ID`,
  `campaign_type` = `SPONSORED_PRODUCTS` / `SPONSORED_BRANDS` / `SPONSORED_DISPLAY`,
  and **`currency` always `NULL`** (values are in the profile's marketplace
  currency, which the report doesn't state).
- Detail tables (Sponsored Products only), all written with `INSERT OR REPLACE`:

  | Table | Report | Primary key | Extra columns |
  |---|---|---|---|
  | `amazon_ad_products` | `spAdvertisedProduct` | `(account_id, date, campaign_id, ad_group_id, asin)` | `sku` (nullable), `units` (`unitsSoldClicks14d`) |
  | `amazon_ad_targeting` | `spTargeting` | `(account_id, date, campaign_id, ad_group_id, targeting)` | `match_type` (nullable) |
  | `amazon_ad_search_terms` | `spSearchTerm` | `(account_id, date, campaign_id, ad_group_id, search_term)` | — |

  Every detail table also carries `campaign_name`, `impressions`, `clicks`,
  `spend` (Amazon's `cost`), `purchases` (`purchases14d`), `sales`
  (`sales14d`), and `synced_at`.

## Change history

`amazon_ads_history_sync.py` reads `POST /history` (*verified live 2026-12-21*):

- **Floor: exactly 90 days**; an older `fromDate` is a 400 naming the floor in epoch ms.
  History older than that is gone for good, so run it nightly.
- **Nothing comes back unscoped.** `{"CAMPAIGN": {}}` returns 0 events. Campaign events need
  `eventTypeIds` (campaign ids; **at most 10 per request**, 400 above that). Child events
  (keywords, targets, ad groups, negatives, ads) need `parents: [{"campaignId": ...}]`.
- **`pageOffset` is a page number**, not a record offset: 0, 1, 2… up to `maxPageNumber`.
  A record offset (200) returns an empty page, which looks like the end of the data.
- **`count` must be 50–200.**
- A KEYWORD query with campaign parents also returns that campaign's PRODUCT_TARGETING
  events and vice versa (the same `totalRecords`). The script asks PRODUCT_TARGETING for
  one page and, when its total equals KEYWORD's, records `duplicate_of_keyword` instead of
  paging it all again. The key `(timestamp_ms, entity_type, entity_id, change_type,
  previous_value, new_value)` drops any duplicates that remain.
- A query is capped at 10,000 records: a slice whose `totalRecords` exceeds it is split
  in half by time until each half fits. Slices are 7 days.
- **No "changed by" field.** Nothing says whether a person, a bid tool or Amazon made a
  change. Infer it from timing (`event_hour`, profile-local), step size and how many
  entities changed in the same second.
- **It throttles hard**: about one call every 10–30 seconds sustained (429 after a few
  quick calls). On an account whose bids a tool adjusts daily, the 89-day backfill can
  take about a day; the nightly 3-day window takes minutes.
- Campaigns asked about: any with Amazon spend in `ad_metrics` in the last 95 days, plus
  any `ENABLED` in the latest `amazon_ad_placement_settings` snapshot when that table
  exists. Paused or archived campaigns with no recent spend are skipped.
- Change types seen: `KEYWORD` / `PRODUCT_TARGETING` `BID_AMOUNT` and `CREATED`,
  `CAMPAIGN` `BUDGET_AMOUNT` and `PLACEMENT_GROUP` (placement adjustment; `metadata`
  names the placement), `NEGATIVE_KEYWORD` `CREATED`, `AD` `STATUS`. SB campaign-level
  events did not come back with `eventTypeIds` (SB keyword bids do).
- `event_date` / `event_hour` are in the profile's time zone (`AMAZON_ADS_TIMEZONE`,
  default `America/Los_Angeles`, the US profiles' zone), matching report dates.
  `previous_value` / `new_value` are Amazon's strings (`'0.58'`), `''` when absent.

## Structure snapshots

The Ads API only returns the **current** state of the account. `amazon_ads_structure_sync.py`
keeps a history of it by writing one row per entity per UTC `snapshot_date`
(*verified live 2026-12-21*). A missed day cannot be backfilled.

- Campaigns: all states, so ids always resolve. Ad groups, keywords/targets and
  negatives: `ENABLED` and `PAUSED` only. SB negative keywords are asked for `enabled`
  only: they have no paused state, and `stateFilter=enabled,paused` is a 400.
- `amazon_ads_campaigns_snapshot`: `budget`, `budget_type`, `bidding_strategy`
  (SP `LEGACY_FOR_SALES` / `AUTO_FOR_SALES` / `MANUAL`; SB the v4
  `bidOptimizationStrategy`; SD the cost type), and placement adjustments. SP
  `top_of_search_pct` / `rest_of_search_pct` / `product_page_pct` read 0 when a
  placement has no adjustment. SB maps `TOP_OF_SEARCH`, `HOME`/`OTHER` (first one
  given) and `DETAIL_PAGE`; NULL means Amazon gave none. `raw_json` keeps the whole
  entity, so nothing is lost to the column mapping.
- `amazon_ads_targets_snapshot.kind`: `keyword` (text, match type, bid) or `target`
  (expression text such as `asinSameAs=B0..`, expression type). `bid` NULL = the
  target inherits the ad group's default bid.
- `amazon_ads_budget_recs_snapshot`: Amazon's suggested daily budget per enabled SP
  campaign, `pct_time_in_budget` as a **fraction** (1.00 = in budget all week) over the
  7-day window Amazon names, and estimated missed impressions, clicks and sales.
- `amazon_ads_bid_recs_snapshot`: `POST /sp/targets/bid/recommendations`
  (`application/vnd.spthemebasedbidrecommendation.v5+json`, `BIDS_FOR_EXISTING_AD_GROUP`),
  up to 100 expressions per ad group per call, for every enabled keyword/target in an
  enabled SP campaign that has an equivalent expression (exact/phrase/broad keywords,
  the four auto-target types, ASIN and category targets). `suggested_low/median/high`
  sorted from Amazon's three values; `current_bid` is the snapshot bid. Both
  recommendation calls compute suggestions and change nothing.
- `amazon_ads_budget_rules_snapshot` (`GET /sp/budgetRules`) is empty on an account
  that uses no budget rules.

## Writes

`amazon_ads_mutate.py` changes the live account. It reuses the same
credentials (the advertising login needs edit rights on the profile, or every
write is a 403), plus optional `AMAZON_ADS_MIN_BID` (default `0.02`, the US
floor; set your marketplace's minimum in its currency).

```bash
python amazon_ads_mutate.py set-bids --plan bid_plan.csv                       # dry run: prints PLAN <id>
python amazon_ads_mutate.py set-bids --plan bid_plan.csv --execute --plan-id <id>
python amazon_ads_mutate.py set-bids --revert reports/amazon_ads_undo/amazon_bids_undo_<ts>.csv
python amazon_ads_mutate.py add-negatives --plan negatives.csv                 # dry run
python amazon_ads_mutate.py check --applied reports/amazon_ads_undo/amazon_bids_undo_<ts>.csv
```

- **Dry run by default, and the client enforces it**: any non-`/list` call
  raises before touching the network until `--execute` is given.
- **`--execute` needs the dry run's `--plan-id`**, a hash of exactly the rows
  that would change, so a plan that moved since review is refused.
- **Undo file first.** Each chunk's pre-image is written (and fsynced) to
  `reports/amazon_ads_undo/` before its request; `--revert FILE` restores it,
  as its own dry-run-first write with its own undo file.
- **Set-bids plan** columns: `kind` (`keyword`/`target`), `id`, `campaign_id`,
  `before`, `after` (aliases `bid_before`/`bid_after`); extra columns are
  carried into the undo file. A row whose live bid no longer equals `before`
  is skipped as drift unless `--force-drift`; raises need `--allow-raises`.
- **Add-negatives plan** columns: `campaign_id`, `ad_group_id`, `keyword_text`,
  optional `match_type` (`NEGATIVE_EXACT` default, `NEGATIVE_PHRASE`). A
  negative that already exists at ad-group or campaign level is skipped, and so
  is one equal to a positive keyword in the ad group (it would switch your own
  keyword off).
- Traps: a target with no bid inherits the ad-group default; the plan sets an
  explicit bid and a revert restores the explicit old value, not the
  inheritance. A negative-keyword create is not idempotent, so a 5xx on create
  is not retried. `check` is read-only and reports bids changed since you set
  them (raised, lowered, back to inheriting, archived).

## Notes

**Coverage.** `ad_metrics` covers Sponsored Products, Sponsored Brands, and
Sponsored Display (`campaign_type` distinguishes them); `amazon_ads_detail_sync.py`'s
three grains are Sponsored Products only — SB/SD use different report shapes
at that level of detail. Amazon DSP is not covered by either script — it uses
a different reporting surface and entity permissions, not the v3
`/reporting/reports` endpoint.

**Attribution columns differ by ad type.** In `ad_metrics`, Sponsored Products
`conversions`/`revenue` come from `purchases14d`/`sales14d` (14-day
attribution); Sponsored Brands and Sponsored Display use the v3 report's plain
`purchases`/`sales` columns. All three detail tables use the 14-day SP columns.
Keep this in mind before summing conversions across `campaign_type`s.

**Old days freeze.** Rows are overwritten only while their date is inside the
lookback window of some run. Attributed purchases keep arriving for up to 14
days after the click, so with the 3-day detail default a row stops updating
about 3 days after the fact and will understate late-attributed sales. Run a
wider `--days 14` periodically if you need settled attribution.

**Detail-table quirks.**
- A missing `asin`, `targeting`, or `search_term` is stored as `''`, not
  `NULL` (they're primary-key columns). Missing numeric metrics become `0`.
- `amazon_ad_targeting.targeting` holds both keyword text and product/
  category targeting expressions; `match_type` tells them apart.
- `amazon_ad_search_terms` has no keyword or match-type column, so a search
  term can't be tied back to the specific keyword that triggered it — only to
  its campaign and ad group.

**Retention.** The detail grains follow the v3 reporting API's retention,
which is much shorter than the campaign-level history in `ad_metrics` — expect
roughly the trailing ~95 days to be available, not deep history.

**Report queueing and retries.** Report generation is asynchronous and can
take 30-45+ minutes when Amazon's queue is congested; both scripts wait up to
`AMAZON_ADS_REPORT_TIMEOUT_MIN` (default 60) before giving up. The shared
`run_report()` flow in `warehouse/connectors/amazon_ads.py`:
- token refresh: up to 5 tries, 30s apart, on connection errors/timeouts only;
- report request: up to 8 attempts — `429` waits `30 × (attempt + 1)` seconds,
  a dropped connection waits 20s, `401` refreshes the token and retries, `425`
  (duplicate) reuses the report already queued; any other non-`200/202` fails
  at once;
- polling: starts at 15s and backs off ×1.25 up to 60s, riding out `401`,
  `429`, `5xx`, and connection drops; a `FAILED` report raises.

**History and snapshot statuses.**
- `amazon_ads_history` (`amazon_ads_history_sync.py`): `ok` when events came back and
  nothing failed; `degraded` (exit 0) when some (slice, type, batch) requests failed but
  others returned, **or when nothing failed but no event came back at all** (an account
  run by a bid tool changes something daily, so empty is not proof of quiet); `error`
  (exit 1) when requests failed and nothing came back; exit 75 + `degraded` when there
  are no campaigns to ask about. `rows_written` is NEW events (overlapping windows
  re-see old ones). Missing credentials: message to stderr, exit 1, no `sync_log` row.
- `amazon_ads_structure` (`amazon_ads_structure_sync.py`): each surface (SP campaigns,
  SB keywords, budget recs…) is independent; any failing logs `degraded` with the
  failures named, a run that wrote nothing logs `error` (exit 1).

**Partial failures and `sync_log`.**
- **Core** (`sync_log.platform = 'amazon'`): one ad product failing doesn't
  stop the others, and its rows are simply missing — the run still logs
  **`ok`** with the rows that landed. The failure only shows in console output
  (`amazon sbCampaigns FAILED: ...`). Only when *every* ad product fails does
  the run log `error`. So check row counts per `campaign_type`, not just
  `last_sync_status`, when SB/SD numbers look absent.
- **Detail** (`sync_log.platform = 'amazon_ads_detail'`): commits after each
  report, so a crash only loses the report in flight. One grain/window failing
  logs the run **`degraded`** (exit code 0); only a run that wrote nothing at
  all logs `error` (exit code 1). If any of `AMAZON_ADS_CLIENT_ID`,
  `AMAZON_ADS_CLIENT_SECRET`, `AMAZON_ADS_REFRESH_TOKEN`,
  `AMAZON_ADS_PROFILE_ID` is unset it exits with a message and writes nothing
  to `sync_log`.
- `run_sync.py` skips the core connector only when `AMAZON_ADS_REFRESH_TOKEN`
  is unset; other missing variables surface as an `error` row.

## Tests

`tests/test_amazon_ads_detail_sync.py` (detail script);
`tests/test_amazon_ads_history_sync.py` (history: page-number paging, the 10,000 cap
split, the duplicate shortcut, dedupe, coverage and `--resume`, batches of ≤10, empty
pull is `degraded`); `tests/test_amazon_ads_structure_sync.py` (structure: row builders
for SP/SB/SD, recommendation expressions, a full snapshot against a fake API, one
failing surface reported not fatal);
`tests/test_amazon_ads_mutate.py` (writes, against a stateful fake API);
`tests/test_amazon_ads_connector.py` (core connector: ≤31-day chunking, one
failing ad product or window keeps the rest). `amazon_auth.py` has no dedicated tests.
