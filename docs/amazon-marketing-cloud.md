# Amazon Marketing Cloud (AMC)

Shopper-level questions that ad reports cannot answer: which ad types work
together, how many shoppers each campaign reached and how often, and which
campaigns bring in new-to-brand buyers. AMC runs your SQL inside Amazon's clean
room and returns only aggregates.

For campaign spend and the SP detail grains, see [Amazon Advertising](amazon-ads.md).
AMC uses the same credentials.

**Status: verified live (December 2026)** on a self-service `SPONSORED_ADS`
instance in the US marketplace. A first `campaign_reach` run's spend,
impressions and clicks matched an independent Amazon spend source for the same
week to within 0.25 %, the gap most likely the window's time zone. That
verifies the request body, headers, flat execution-id response, the
CSV-with-header result and the microcent spend unit. Items still marked
*unconfirmed* were not exercised.

## Scripts

| Script | Type | Covers |
|---|---|---|
| `amc_runner.py` | standalone, read-only toward the ad account | saves each query in `amc_queries/*.sql` in AMC as a named query (`<prefix><name>`, default `wh_`), runs it for a date window, polls, downloads the CSV, replaces that window's rows in `amc_<query>`; logs every execution in `amc_executions` |

**Saved queries.** Every query file is also a saved AMC
workflow named `<prefix><file stem>` (`AMAZON_AMC_WORKFLOW_PREFIX`, default
`wh_`), visible by name in the AMC UI, and runs are
submitted by that name. The saved SQL starts with a comment naming its file:
**the file is the master copy**; an edit made in the AMC UI is overwritten on
the next run (or `save`). Nothing else in the instance is touched: `save
--prune` deletes only `<prefix>*` queries whose file is gone. Saved queries change
no ads, budgets or audiences.

Endpoints (base `https://advertising-api.amazon.com` for `AMAZON_ADS_REGION=NA`):
`GET /amc/instances`, `GET /amc/instances/{id}/advertisers`,
`GET|POST /amc/reporting/{instanceId}/workflows`,
`GET|PUT|DELETE .../workflows/{workflowId}` (saved queries),
`POST /amc/reporting/{instanceId}/workflowExecutions` (by `workflowId`; ad-hoc
SQL under `workflow.sqlQuery` only as a fallback), `GET .../workflowExecutions/{id}`,
`GET .../workflowExecutions/{id}/downloadUrls`.

## What AMC does NOT give you

- **No shopper-level rows.** `user_id` can be grouped on inside a query but never
  output. Rows below the privacy threshold (most columns need 100+ distinct
  shoppers) are **dropped** from ad-hoc results, so a result's totals can be
  lower than the account's real totals.
- **No customer-list upload on a self-service instance.** The upload endpoints
  return 400 there; Ads data manager needs Amazon to link the instance to a
  manager account.
- **No DSP data** unless you run DSP: on a Sponsored Ads-only account the `dsp_*` tables are empty.

## Setup

1. **Ads API access first.** AMC uses the same LWA app, refresh token and
   `advertising::campaign_management` scope as [amazon-ads.md](amazon-ads.md#setup).
   There is no separate AMC key.
2. **Create the instance.** In the Amazon Ads console, open Amazon Marketing
   Cloud under Measurement & Reporting and accept the terms, signed in as the
   same login that gave the Ads API consent. A self-service instance is created
   on the first `GET /amc/instances` and takes about 5 minutes (`creationStatus`
   goes `IN_PROGRESS` to `COMPLETED`). If the API says terms must be accepted,
   do the console step.
3. **Find the ids.** The entity id is `accountInfo.id` of the profile in the
   Ads API's `GET /v2/profiles` (it starts `ENTITY`), and the AMC
   console's instance page shows it as "Entity ID". The `amzn1.ads-account...`
   id the console also shows is the global account id, which these calls do
   not take. Set `AMAZON_AMC_ADVERTISER_ID`, then run:

   ```bash
   python amc_runner.py instances
   ```

   It prints each instance and, once `COMPLETED`, its advertisers. The
   advertiser id is the sponsored-ads **entity id** (`ENTITY...`, also visible
   in the console URL), **not** the Ads profile id.
4. **Paid features.** Amazon Insights (Flexible Shopping Insights, Audience
   Segment Insights) is free to subscribe to under *Paid features* in the AMC
   console until 2026-12-31. For a vendor, FSI needs the vendor account to own
   the Brand Registry. None of the shipped queries need it.

5. **No S3 bucket.** The AMC console offers a CloudFormation link to create a
   results bucket. Skip it: the runner downloads each result from the
   short-lived URL AMC returns. A bucket is only for S3 result delivery or
   data upload, neither of which this repo uses.

| Variable | Notes |
|---|---|
| `AMAZON_ADS_CLIENT_ID` / `_SECRET` / `_REFRESH_TOKEN` | shared with the Ads connectors |
| `AMAZON_ADS_REGION` | `NA` (default), `EU` or `FE` |
| `AMAZON_AMC_INSTANCE_ID` | from `amc_runner.py instances`; required by `run` |
| `AMAZON_AMC_ADVERTISER_ID` | the `ENTITY...` id; required by `run` and `instances` |
| `AMAZON_AMC_MARKETPLACE_ID` | optional, default `ATVPDKIKX0DER` (US) |
| `AMAZON_AMC_TIMEZONE` | optional, the window's time zone, default `America/New_York` |
| `AMAZON_AMC_WORKFLOW_PREFIX` | optional, prefix of the saved query names, default `wh_` |
| `AMAZON_AMC_DAILY_LIMIT` | optional, `backfill`'s submissions per UTC day, default 350 |

`run` exits with an error naming any missing required variable before it
touches the database. `run --dry-run` needs none of them.

## Usage

```bash
python amc_runner.py instances                       # read-only probe
python amc_runner.py run --dry-run                   # queries + window; no network, no DB
python amc_runner.py run                             # all queries, last full Mon-Sun week
python amc_runner.py run --period month              # last full calendar month
python amc_runner.py run --query ntb_by_campaign --start 2026-11-01 --end 2026-11-30
python amc_runner.py run --force                     # re-run a window already loaded
python amc_runner.py backfill --since 2024-01        # missing month windows, within the daily budget
python amc_runner.py backfill --dry-run              # what it would submit
python amc_runner.py save                            # save/update every query in AMC, run nothing
python amc_runner.py save --prune                    # ...and delete <prefix>* queries with no file
```

| Flag (`run`) | Default | Meaning |
|---|---|---|
| `--query` | all tagged for `--period` | comma-separated query names (file stems in `amc_queries/`); runs them whatever their `periods` |
| `--period` | `week` | `week`: the latest Mon-Sun week ending 2+ days ago; `month`: the latest calendar month ending 2+ days ago |
| `--start` / `--end` | — | inclusive dates; override `--period`; both or neither. Warns if `--end` is inside the 2-day data lag |
| `--wait-minutes` | 90 | how long to poll before leaving executions pending for the next run |
| `--force` | off | submit even if this query + window + SQL is already loaded |
| `--dry-run` | off | print the plan only |

**Adding a query.** Drop `amc_queries/<name>.sql` (lowercase, digits, `_`).
Start it with `-- description: ...`. Put comments on their own lines only: AMC
takes the SQL as one line, so the runner joins the lines and refuses an inline
`--` rather than let it comment out the rest of the query. The table
`amc_<name>` is created on first load, with one column per result column.
A header line `-- lookback_days: N` makes the query run over the N days ending
with the run's window instead of the window itself (its rows are stored under
that wider window); the repeat-purchase queries use 365.
`-- periods: week, month` says which scheduled runs include the query
(default `week` only). A `run` with `--query` or `--start/--end` ignores it.
The weekly pipeline runs `--period week` and `--period month`; the month run
only submits after a month ends (loaded months are skipped).
`{{term_class(<column>)}}` expands to the shared brand / competitor /
non-brand `CASE` ([search-term-classes.md](search-term-classes.md)), so terms
are classified inside AMC before the privacy threshold drops small ones. Those
queries need your `warehouse/search_term_classes.json`; until it exists the
runner skips them with a note and runs the rest.
`-- history_months: N` limits `backfill` to the last N months for that query
(Brand Store tables keep 13 months: 12; segment membership is current only: 1).
Every run also saves the query in AMC (`<prefix><name>`). If that save fails the
query still runs inline and the run is `degraded`.

## Shipped queries

| Query → table | Grain | Source tables |
|---|---|---|
| `ntb_by_campaign` → `amc_ntb_by_campaign` | `ad_product_type`, `campaign_id`, `campaign` | SP/SD from `amazon_attributed_events_by_traffic_time`, SB from `..._by_conversion_time` (Amazon's guidance for matching the console) |
| `ad_type_overlap` → `amc_ad_type_overlap` | `saw_sp`, `saw_sb`, `saw_sd` (0/1 each) | impressions in `sponsored_ads_traffic`, purchases by conversion time |
| `campaign_reach` → `amc_campaign_reach` | `ad_product_type`, `campaign_id`, `campaign` | `sponsored_ads_traffic` |
| `time_to_conversion` → `amc_time_to_conversion` | `ad_product_type`, `touch` (`AD_CLICK` / `AD_IMP`), `lag_bucket` | `amazon_attributed_events_by_conversion_time` (`SECONDS_BETWEEN` the credited touch and the purchase) |
| `frequency_conversion` → `amc_frequency_conversion` | `impression_bucket` | impressions per shopper in `sponsored_ads_traffic`, purchasers by conversion time |
| `ntb_by_search_term` → `amc_ntb_by_search_term` | `customer_search_term` | SP rows of `amazon_attributed_events_by_traffic_time` |
| `asin_cross_sell` → `amc_asin_cross_sell` | `advertised_asin`, `purchased_asin` (`same_asin` 0/1) | clicks' `creative_asin` in `sponsored_ads_traffic` × `tracked_asin` purchases |
| `fsi_exposure_share` → `amc_fsi_exposure_share` | `exposure_type`, `new_to_brand` | `conversions_all` (**Amazon Insights**, paid feature) |
| `repeat_purchase_cohorts` → `amc_repeat_purchase_cohorts` (365-day lookback) | `first_year`, `first_month`, `ad_exposed` | `amazon_retail_purchases` (**Amazon Retail Purchases**, paid feature) × `sponsored_ads_traffic` |
| `repurchase_interval` → `amc_repurchase_interval` (365-day lookback) | `gap_bucket` | `amazon_retail_purchases` |
| `store_traffic_by_ingress` → `amc_store_traffic_by_ingress` | `ingress_type`, `channel`, `device_type` | `amazon_brand_store_page_views` (**Brand Store Insights**, paid feature) |
| `store_visitor_conversion` → `amc_store_visitor_conversion` | `ingress_type` | store page views × `conversions_all` purchases at or after the first visit |
| `store_page_performance` → `amc_store_page_performance` | `store_name`, `page_id`, `page_title` | `amazon_brand_store_page_views` |
| `store_asin_engagement` → `amc_store_asin_engagement` | `asin`, `event_type`, `event_sub_type`, `widget_type` | `amazon_brand_store_engagement_events` |
| `ntb_by_asin` → `amc_ntb_by_asin` | `tracked_asin` | attributed events (SP/SD traffic time, SB conversion time): "gateway" ASINs first-time buyers of the brand start with |
| `halo_by_campaign` → `amc_halo_by_campaign` | `ad_product_type`, `campaign_id`, `campaign` | attributed events: promoted vs brand-halo (`total_* - *`) sales |
| `funnel_by_exposure` → `amc_funnel_by_exposure` | `event_category`, `event_subtype`, `exposure_type` | `conversions_all` (Amazon Insights): detail page views, carts, S&S, orders, searches |
| `first_touch_path` → `amc_first_touch_path` | `first_touch`, `saw_sp`, `saw_sb`, `saw_sd` | first ad type touched (`sponsored_ads_traffic`) before each purchaser's first attributed purchase |
| `ntb_customer_value` → `amc_ntb_customer_value` (365-day lookback, week only) | `acquired_year`, `acquired_month` | NTB buyers from attributed events × their `amazon_retail_purchases` in the year |
| `placement_performance` → `amc_placement_performance` | `ad_product_type`, `placement_type` | `sponsored_ads_traffic`: reach, impressions, clicks, spend |
| `placement_conversion` → `amc_placement_conversion` | `ad_product_type`, `placement_type`, `traffic_event_subtype` | attributed events by placement: purchases, NTB, DPV, add to cart |
| `match_type_performance` → `amc_match_type_performance` | `part` (`traffic` / `conversions`), `ad_product_type`, `match_type` | SP/SB traffic and attributed purchases by match type (read the two parts side by side) |
| `subscribe_and_save` → `amc_subscribe_and_save` | `asin`, `exposure_type` | `conversions_all` `snsSubscription` events |
| `search_term_path` → `amc_search_term_path` | `customer_search_term` | each shopper's first SP click in the window × any later attributed purchase |
| `search_path_split` → `amc_search_path_split` | `path`, `seen_lag`, `new_to_brand` | every purchase in `conversions_all` (**Amazon Insights**) by the buyer's last sponsored-ad touch in the 14 days before it: `branded_click`, `nonbranded_click`, `branded_seen`/`nonbranded_seen` (ad seen on that kind of search, not clicked: a proxy for organic search, since vendors can't get Search Query Performance), `other_click`/`other_seen` (SB and SD traffic has no search term), `no_ad`. Monthly only. Touches before the window start are missed |
| `first_ad_to_purchase` → `amc_first_ad_to_purchase` (month only) | `first_ad`, `first_class` (`branded` / `non_branded` / `none`), `lag_bucket`, `new_to_brand` | every brand purchaser in `conversions_all` (**Amazon Insights**) by the time from their FIRST sponsored-ad touch in the window to their first purchase (`time_to_conversion` measures from the credited touch instead). `0: no ad touch` = bought with no brand ad seen in the window. Ties at the first timestamp take the alphabetically first ad type and class. Touches before the window start are missed, so long lags are a floor |
| `branded_search_exposure` → `amc_branded_search_exposure` (month only) | `exposure` (`clicked_brand_ad` / `shown_only`) | shoppers shown a brand ad on a brand-name search (`term_class` brand / own_asin), and how many bought the brand (any purchase, `conversions_all`) within 14 days. **AMC cannot see a branded search with no brand ad**, so this is clicked vs shown-only, not exposed vs unexposed. Impression and click events are separate rows: filtering `impressions > 0` would count 0 clicks |
| `hour_of_day` → `amc_hour_of_day` | `part`, `day_of_week`, `hour` | traffic and attributed purchases by day and hour (advertiser time zone) |
| `buyer_segments_inmarket` → `amc_buyer_segments_inmarket` (month only) | `segment_id`, `segment_name` | `audience_segments_amer_inmarket` (US, `segment_marketplace_id = 1`) × brand buyers (`conversions_all`) and shoppers reached; `ALL` row = totals |
| `buyer_segments_lifestyle` → `amc_buyer_segments_lifestyle` (month only) | `segment_id`, `segment_name` | same, lifestyle segments |
| `term_class_performance` → `amc_term_class_performance` | `part`, `ad_product_type`, `term_class` | SP/SB traffic and attributed purchases by search-term class (brand / competitor / non-brand / own or other ASIN page) |
| `competitor_term_products` → `amc_competitor_term_products` | `competitor_brand`, `tracked_asin` | brand products bought (purchases, sales, NTB) after a search naming each competitor |
| `competitor_term_performance` → `amc_competitor_term_performance` | `part`, `ad_product_type`, `competitor_brand` | SP/SB traffic and attributed purchases (incl. NTB) for searches naming each competitor |
| `term_class_by_placement` → `amc_term_class_by_placement` | `part`, `ad_product_type`, `placement_type`, `match_type`, `term_class` | the same split by placement and match type |

**Reading them.**
- `frequency_conversion` and `ad_type_overlap` show association, not effect:
  shoppers who see many ads are mostly already shopping the brand (in the
  first verified week the purchase rate rose from near 0 % at 1 impression to
  ~10 % at 21+).
- `time_to_conversion` counts the touch AMC credited, which is usually the
  last click; most SP purchases land within an hour of it.
- `asin_cross_sell`: `creative_asin` is filled for only some SP/SD events and
  never for SB, so it covers part of the clicks. A shopper who clicked ads for
  two ASINs counts under both: compare shares within an advertised ASIN.
- `ntb_by_search_term`, `asin_cross_sell`: rows under AMC's threshold are
  dropped, so totals are below the account's.
- The 365-day queries are a fresh trailing-year snapshot each run: report the
  latest window. "First purchase" means first inside that year.
- `conversions_all` and `amazon_retail_purchases` dates are UTC only.
- Brand Store (*verified 2026-12-17*): `ingress_type` comes back as a numeric
  code (`2`, `4`, NULL) whose meaning the docs do not give; `channel` was NULL
  in every row. A small store's pages and ingress rows are small, and many
  fall under the privacy threshold.
  `store_asin_engagement` is mostly widget impressions (`IMPRESSION` /
  `RENDER`, `VIEWABLE`); filter `event_type` for clicks.
- Paid features (Amazon Insights, Amazon Retail Purchases, Prime Video
  Insights, Brand Store Insights) are free to query until 2026-12-31 (Amazon's docs say `conversions_all` and the segment
  tables are free into 2027); cost after that is unknown. Remove the
  paid-feature files (and `save --prune`) if they start costing money.
- Once `backfill` has run, queries have both weekly and **monthly** windows
  (Brand Store keeps 13 months). Pick one grain: `julianday(window_end) -
  julianday(window_start)` is 7 for weeks, 28-31 for months.
- Audience segments are **current membership** (refreshed daily), not who was
  in the segment at the time: run them for recent windows only. The index
  `(buyers / ALL buyers) / (reached / ALL reached)` > 1 means the segment is
  more common among buyers than among everyone the ads reached.
- `match_type_performance`: `TARGETING_EXPRESSION` = manual product/category
  targeting, `TARGETING_EXPRESSION_PREDEFINED` = auto targeting.
- `placement_conversion`: sponsored ads credit clicks; every row so far is
  `AD_CLICK`.
- Tried and dropped: device/OS conversion (both columns NULL for sponsored
  ads). Portfolio reach and video engagement are easy to add if your account
  uses portfolios or video creatives.

## Tables

| Table | Grain | Notes |
|---|---|---|
| `amc_executions` | `execution_id` | **coverage**: one row per submission: query, SQL hash, window, AMC status, `rows_loaded`, `loaded_at`. "No rows in `amc_<q>` for a window" means nothing until this says the window was loaded |
| `amc_<query>` | `window_start`, `window_end` + the query's own grain | every row also has `execution_id`, `synced_at`. A reload of a window deletes and re-inserts it in one transaction. Columns are untyped: numbers stored as numbers, empty cells as `NULL` |

`window_start` / `window_end` are AMC's bounds: `YYYY-MM-DDT00:00:00`, end
**exclusive** (`--end 2026-11-30` is stored as `2026-12-01T00:00:00`).
Results for different windows are separate aggregates: **never sum
`reach`, `users` or `purchasers` across windows** (the same shopper is in
several), and never add AMC sales to `ad_metrics` sales.

## Notes

1. **Data lag.** AMC publishes events up to ~48h late, so default windows end
   at least 2 days ago (*documented, unconfirmed live*).
2. **Window end is nominal.** AMC does not promise every event falls inside the
   window, and does not document whether the end is inclusive. We send
   midnight-to-midnight with the end exclusive.
3. **Units.** `sponsored_ads_traffic.spend` is in microcents (the query divides
   by 100,000,000). `click_cost` in the attributed-events tables is millicents.
   Sales columns are in the marketplace currency.
4. **Attribution differs by ad type** (see `ntb_by_campaign`). `purchases` /
   `product_sales` are promoted ASINs only; `total_*` include brand halo.
5. **Resume, never duplicate.** If an execution is still running at
   `--wait-minutes`, it stays `RUNNING` in `amc_executions` and the next run
   polls it instead of submitting again, even when the default window has
   moved on to a new week (its result still loads under its own window). An
   execution is reused only while its SQL hash matches: editing a query file
   re-runs it, and leaves an old pending execution of that query unloaded.
6. **Limits.** 10 concurrent executions per instance; more are queued, not
   refused. **There is a daily cap per advertiser** (*verified 2026-12-17*,
   not in Amazon's docs): after ~455 executions accepted in one UTC day, every
   further one came back `REJECTED` with "too many executions have already been
   run against one or more of the advertiser IDs on the instance today. Please
   retry your execution after 00:00 UTC". `REJECTED` is final for that
   execution (status `degraded`/`error`); its window is simply submitted again
   later. On 2026-12-18, 435 in one UTC day (350 + 85) were all accepted, so
   the cap sits between 435 and ~455; the default budget of 350 keeps room
   for ad-hoc runs. **A submit whose `amc_executions` insert fails** (seen
   2026-12-18: "attempt to write a readonly database", transient) leaves a
   run AMC accepted but the warehouse doesn't know: list them with
   `GET /amc/reporting/{instance}/workflowExecutions?minCreationTime=<UTC, no Z>`
   (a trailing `Z` is refused with HTTP 400), insert one row per execution
   (`workflowId` <prefix><name> -> query, `timeWindowStartOriginal`/`EndOriginal` ->
   window), then run `backfill` to load them before they expire (24 h). **Backfill with `backfill`, not loops of `run`:** it lists every
   month window from `--since` with no loaded or pending execution under the
   query's current SQL (rejected ones included), newest first, submits at most
   `--daily-limit` (env `AMAZON_AMC_DAILY_LIMIT`, default 350, counting this
   warehouse's submissions since 00:00 UTC; runs started in the AMC UI are not
   counted) and then waits on and loads everything pending. A daily pipeline
   step running `backfill` does this until history is complete, then submits
   nothing.
7. **Content type** (*unconfirmed*): the guides send `application/json`, the
   spec lists `application/vnd.amcworkflowexecutions.v1+json`. The client
   sends the first and retries once with the second on HTTP 415.
8. **Result files.** CSV with a header row (*verified 2026-12-17*); up to 5
   parts and URLs valid 10 minutes (*documented*; every result so far was one
   small part). The runner fetches them immediately and decompresses
   a part if it starts with the gzip magic bytes.
9. **Failure reason.** The status response has no reason field, so a FAILED
   execution stores the whole response (truncated) in `status_reason`.
10. **Attributed-events rows are not all purchases.** The
   `amazon_attributed_events_*` tables also carry non-purchase conversions with
   `purchases = 0`. Counting "buyers" as users with any row overstated them
   about 5x in the first `ad_type_overlap` run (*verified 2026-12-17*); the
   query now keeps users with `SUM(purchases) > 0`.
11. **A missing saved query is HTTP 400**, `"Workflow with ID ... does not
   exist"`, not 404 (*verified 2026-12-17*). `get_workflow` treats both as
   missing. Saved-query endpoints use `application/vnd.amcworkflows.v1+json`
   (the 415 fallback covers it).
12. **History.** A full backfill (34 queries × ~36 months) is more than one
   day's cap: the first ~450 submissions load and the rest are rejected and
   re-submitted by `backfill` over the next days. Check `amc_executions` for
   coverage before reading a month.
   **Retention.** Amazon backfilled instances to June 2023 for sponsored ads
   traffic, attributed events and `conversions_all`, then keeps up to 5 years;
   Brand Store and audience segment tables keep 13 months.

## Status

`sync_log` platform `amc`.

| Outcome | Status | Exit |
|---|---|---|
| every query loaded or already loaded | `ok` | 0 |
| no failures, some still running at `--wait-minutes` | `degraded` | 75 (pipeline step sets `tolerate_pause`) |
| some failed, some loaded | `degraded` | 1 |
| failures and nothing loaded, or an exception | `error` | 1 |

`warehouse_health.py` expects a run every 9 days (weekly step plus slack),
and stays quiet until `amc` has logged once.

## Tests

`tests/test_amc_runner.py`: SQL compaction and the shipped query files, the
week/month windows around the data lag, CSV parsing (gzip, multi-part,
reserved names, coercion), window replacement and new columns, the
submit/poll/load loop against a fake client (resume, skip, `--force`, changed
SQL, partial failure, pause), status/exit mapping, and the HTTP client's body,
headers, 401 refresh and 415 fallback; saved queries (run by name, inline
fallback on a failed save, create/update/unchanged, prune refuses names without
the prefix), skipping term-class queries with no rules file and the `periods` header.
