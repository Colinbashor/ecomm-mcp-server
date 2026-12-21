# Amazon Vendor Central (1P)

A **vendor** sells to Amazon wholesale; Amazon then sells to shoppers. This page covers the
read-only scripts that pull the vendor side: Vendor Retail Analytics reports (what Amazon
sold, shipped, viewed and holds, per ASIN per day), the purchase orders Amazon sends you,
what Amazon paid you, line by line, net of co-op and every other deduction, Amazon's demand
forecast, and Data Kiosk's weekly vendor analytics.

> **Never add vendor numbers to Shopify or seller numbers.** Vendor "sales" are Amazon's retail
> sales of stock it already bought from you at wholesale. Seller orders (`orders` where
> `platform='amazon'`, [amazon-seller.md](amazon-seller.md)) are your own retail sales. A sum of
> the two is not a brand number. Inside the vendor tables, never sum rows across
> `distributor_view` or `selling_program` either (Trap 5). Ad-attributed vendor sales are at
> retail price, so don't compute ROAS against your wholesale revenue.

The funding agreements behind Amazon's deductions (co-op, damage and freight allowances,
Subscribe & Save, cost support) can be recorded in a gitignored local file; see
[amazon-vendor-agreements.md](amazon-vendor-agreements.md).

## Scripts

| Script | Type | Endpoints | Tables |
|---|---|---|---|
| `amazon_vendor_sync.py` | standalone | Reports API 2021-06-30: `GET_VENDOR_SALES_REPORT`, `GET_VENDOR_TRAFFIC_REPORT`, `GET_VENDOR_INVENTORY_REPORT`, `GET_VENDOR_NET_PURE_PRODUCT_MARGIN_REPORT` (create → poll → download, gzip JSON) | `amazon_vendor_{sales,traffic,inventory,net_ppm}_daily` and `..._daily_total`, `amazon_vendor_coverage` |
| `amazon_vendor_po_sync.py` | standalone | Vendor Orders API v1: `getPurchaseOrders`, `getPurchaseOrder`, `getPurchaseOrdersStatus` (GET only; `nextToken` paging, 100 per page) | `amazon_vendor_po`, `amazon_vendor_po_items`, `amazon_vendor_po_item_status`, `amazon_vendor_po_coverage` |
| `amazon_vendor_remittance_sync.py` | standalone | Finance Remittance API 2026-03-17: `getRemittanceHeaders` (payment-date window ≤ 90 days, `nextToken`), `getRemittance` (one payment's lines, `nextTokenForLineItems`) | `amazon_vendor_remittance`, `amazon_vendor_remittance_lines`, `amazon_vendor_remittance_coverage` |
| `amazon_vendor_forecast_sync.py` | standalone | Reports API: `GET_VENDOR_FORECASTING_REPORT` (`sellingProgram`, **no date range**) | `amazon_vendor_forecast` |
| `amazon_vendor_kiosk_sync.py` | standalone | Data Kiosk 2023-11-15: `createQuery` → `getQuery` → `getDocument`, GraphQL `analytics_vendorAnalytics_2024_09_30.manufacturingView` at WEEK grain, ≤ 13 weeks per query, JSONL document | `amazon_vendor_kiosk_weekly`, `amazon_vendor_kiosk_weekly_total`, `amazon_vendor_catalog`, `amazon_vendor_kiosk_coverage` |

Shared plumbing lives in `warehouse/amazon_vendor.py`: the vendor LWA token, the report
create/poll/download, FATAL-reason classification. All calls go through `warehouse/net.py`.
Nothing here is wired into `run_sync.py`, and nothing writes to the shared `orders` table: vendor
sales are ASIN × day, not order lines.

What the vendor account does NOT have: order-level or customer-level data, sessions, Buy Box %,
or conversion rate. The seller `GET_SALES_AND_TRAFFIC_REPORT` returns 403 on the vendor token.
Glance views are the only traffic measure. There is also **no API for co-op agreement terms or
accrual balances** (Trap 15).

### Vendor SP-API surface, probed live 2026-12

Every vendor-capable API in Amazon's model repository and every vendor report type in the
report-type index was tried with a vendor token (US marketplace):

| Surface | Result | In the warehouse? |
|---|---|---|
| Retail Analytics reports: sales, traffic, inventory, net PPM | 200, data | yes, `amazon_vendor_sync.py` |
| Vendor Orders API | 200, data | yes, `amazon_vendor_po_sync.py` |
| Finance Remittance API | 200, data | yes, `amazon_vendor_remittance_sync.py` |
| `GET_VENDOR_FORECASTING_REPORT` | DONE, ASIN × 48 weeks | yes, `amazon_vendor_forecast_sync.py` |
| Data Kiosk `vendorAnalytics` | DONE, weekly per ASIN | yes, `amazon_vendor_kiosk_sync.py` |
| `GET_VENDOR_REAL_TIME_SALES_REPORT` / `_INVENTORY_REPORT` / `_TRAFFIC_REPORT` | DONE, hourly per ASIN, 30-day lookback, ≤ 14 / 7 days per request | not yet: would fill the ~3-day gap before the daily report publishes |
| `GET_COUPON_PERFORMANCE_REPORT` / `GET_PROMOTION_PERFORMANCE_REPORT` | DONE with `campaignStartDateFrom/To` / `promotionStartDateFrom/To` | not yet |
| Retail Analytics `distributorView=SOURCING` (sales, inventory) | DONE | yes, `--distributor-view SOURCING` |
| Product Pricing (`competitivePrice`, `items/{asin}/offers`) | **403** on the vendor token | no (a seller token can read public offers) |
| Catalog Items `salesRanks` | 200 on the vendor token | no |
| Vendor Shipments API | 200, empty when ASNs are submitted another way | no |
| Promotions API 2025-12-01 | 403 | no (*not verified* whether a role is missing or vendors are unsupported) |
| Vendor Direct Fulfillment | 403 unless you are a Direct Fulfillment vendor (*assumed*) | no |
| Vendor Invoices / Transaction Status | write-only (`submitInvoices`) / status of your own submissions | no |

## Setup

One SP-API app can be authorized in both a Seller Central and a Vendor Central account; the
vendor side then needs one extra variable.

| Variable | Notes |
|---|---|
| `SPAPI_CLIENT_ID` / `SPAPI_CLIENT_SECRET` | shared with the seller scripts ([amazon-seller.md](amazon-seller.md#setup)) |
| `SPAPI_VENDOR_REFRESH_TOKEN` | **vendor only.** The refresh token from authorizing the same app inside Vendor Central (follow Amazon's current self-authorization guide). The app's roles must cover the vendor retail analytics reports and Vendor Orders read access (*assumed* role names) |
| `SPAPI_MARKETPLACE_ID` | required (`ATVPDKIKX0DER` for US) |
| `SPAPI_REGION` | default `NA` |

`SPAPI_REFRESH_TOKEN` stays the **seller** token, and every seller script reads it unchanged. Never
swap them. A vendor call made with the seller token returns 403, and so does the reverse (verified
2026-11-30), so a mix-up fails loudly. `connectors/amazon_orders._access_token` is hard-wired to the
seller token, which is why the vendor scripts have their own token function (`warehouse/amazon_vendor.py`).
**Brand Analytics** belongs to whichever account holds the brand in Brand Registry. If that is the
vendor account, set `SPAPI_BA_ACCOUNT=vendor`; see
[amazon-brand-analytics.md](amazon-brand-analytics.md) for which BA reports a vendor can pull. If any
required variable is unset, every vendor script prints which one to stderr and exits 1 without
calling Amazon.

The remittance script needs the app's **Finance and Accounting** role (per the API model).

## Usage

```bash
python amazon_vendor_sync.py --dry-run                 # plan + vendor token check; no reports, no writes
python amazon_vendor_sync.py                           # trailing 14 published days, all four reports
python amazon_vendor_sync.py --only sales,traffic --days 28
python amazon_vendor_sync.py --start 2022-12-15 --end 2026-11-27 --resume   # full backfill, restartable
python amazon_vendor_sync.py --only sales --distributor-view SOURCING
python amazon_vendor_sync.py --only sales --selling-program BUSINESS

python amazon_vendor_po_sync.py --dry-run              # window + token check; no PO calls, no writes
python amazon_vendor_po_sync.py                        # created/changed/updated in the last 60 days + open POs
python amazon_vendor_po_sync.py --start 2026-01-01     # everything the API still holds (~5 months)

python amazon_vendor_remittance_sync.py --dry-run      # windows + token check; no remittance calls, no writes
python amazon_vendor_remittance_sync.py                # payments dated in the last 30 days
python amazon_vendor_remittance_sync.py --start 2020-01-01   # everything the API holds (clamped to 1 year)
python amazon_vendor_remittance_sync.py --refetch-lines      # re-pull lines of settled payments too

python amazon_vendor_forecast_sync.py --dry-run        # token check; no report, no writes
python amazon_vendor_forecast_sync.py                  # latest RETAIL forecast
python amazon_vendor_forecast_sync.py --selling-program FRESH

python amazon_vendor_kiosk_sync.py --dry-run           # query plan + token check; no queries, no writes
python amazon_vendor_kiosk_sync.py                     # last 4 complete Sun-Sat weeks
python amazon_vendor_kiosk_sync.py --start 2024-12-01 --resume   # 2-year backfill, restartable
```

`amazon_vendor_sync.py` flags:

| Flag | Default | Applies to | Meaning |
|---|---|---|---|
| `--only` | all four | — | comma list of `sales`, `traffic`, `inventory`, `net_ppm` |
| `--days N` | 14 | — | trailing window ending `today − 3` (ignored with `--start`) |
| `--start` / `--end` | — / `today − 3` | — | explicit window. An end of today or later is clamped to yesterday |
| `--resume` | off | — | skip days `amazon_vendor_coverage` already records `complete` or `out_of_range` |
| `--distributor-view` | `MANUFACTURING` | sales, inventory | or `SOURCING` |
| `--selling-program` | `RETAIL` | sales, inventory | or `BUSINESS`, `FRESH` |
| `--max-in-flight` | 4 | — | reports queued at Amazon at once |
| `--allow-partial` | off | — | exit 0 instead of 75 when a day is not published yet |
| `--dry-run` | off | — | prints the report plan (with `--resume`, it reads coverage read-only), exchanges the token, requests nothing, writes nothing, logs nothing |

Without `--resume`, every run re-pulls the whole window. That is deliberate for the trailing
window, which picks up restated days. Use `--resume` for backfills.

`amazon_vendor_po_sync.py` flags: `--days N` (default 60, window ending now), `--start` /
`--end` (UTC dates; `--end` is exclusive and defaults to now), `--dry-run`.

`amazon_vendor_remittance_sync.py` flags: `--days N` (default 30: payment dates in the last N
days including today), `--start` / `--end` (payment dates, inclusive; `--end` defaults to today
UTC; a start older than 364 days is clamped, with a message), `--refetch-lines` (re-pull line
items even for payments already stored `lines_complete = 1`), `--dry-run` (prints the windows,
exchanges the token, calls nothing else, writes nothing). The range is split into ≤ 90-day windows.
Without `--refetch-lines`, a settled payment's header is refreshed but its lines are not re-pulled.

`amazon_vendor_forecast_sync.py` flags: `--selling-program` (`RETAIL` default, or `FRESH`),
`--dry-run` (exchanges the token, requests no report, writes nothing). It has no date flags,
because Amazon serves only the latest forecast.

`amazon_vendor_kiosk_sync.py` flags: `--weeks N` (default 4: the trailing complete Sun–Sat weeks
whose Saturday is at least 3 days old), `--start` (the week containing this date; clamped to the
2-year floor), `--end` (the last complete week ending on or before this date), `--resume` (skip
weeks `amazon_vendor_kiosk_coverage` records `complete`), `--dry-run` (prints the plan; with
`--resume` it reads coverage read-only; exchanges the token, submits nothing, writes nothing).

## Tables

| Table | Grain | Notes |
|---|---|---|
| `amazon_vendor_sales_daily` | date × ASIN × view × program | `ordered_revenue`, `ordered_units`, `shipped_revenue`, `shipped_cogs`, `shipped_units`, `customer_returns`, `currency`. Ordered measures are **NULL** (not 0) under `SOURCING`, which does not report them. Values can be negative (an ASIN-day with net cancellations) |
| `amazon_vendor_sales_daily_total` | date × view × program | the report's own aggregate section |
| `amazon_vendor_traffic_daily` (+`_total`) | date × ASIN | `glance_views` (product detail page views) |
| `amazon_vendor_inventory_daily` (+`_total`) | date × ASIN × view × program | on-hand, open PO, received, aged 90+, unhealthy units and cost; rates as **fractions** (`*_rate_frac`, 0.0012 = 0.12 %); `avg_vendor_lead_time_days`. On-hand is a level: never sum it across days |
| `amazon_vendor_net_ppm_daily` (+`_total`) | date × ASIN | `net_ppm_frac`, Amazon's net pure product margin as a fraction. Average it (revenue-weighted), never sum. A day with no shipments (a holiday) reports exactly 0.0: that is "undefined", not a zero margin, and it sinks an unweighted average |
| `amazon_vendor_coverage` | report × options_key × date | what was asked and what came back: `complete`, `not_published`, `missing`, `mismatch`, `out_of_range`, `cancelled`; recon values; `last_updated_date`; `attempts` |
| `amazon_vendor_po` | PO | header: state (`New` / `Acknowledged` / `Closed`), type, date, ship window, ship-to FC code, `ordered_eaches`, `ordered_net_cost` (Σ qty × net cost), `ordered_list_value`, `first_seen_at` |
| `amazon_vendor_po_items` | PO × line | ASIN, ordered quantity (**current**, see Trap 9), unit, eaches, `net_cost` (wholesale per unit), `list_price` |
| `amazon_vendor_po_item_status` | PO × line | `original_ordered_quantity`, `ordered_quantity`, `cancelled_quantity`, `accepted_quantity`, `rejected_quantity`, `received_quantity`, `receive_status`, `last_receive_date` |
| `amazon_vendor_po_coverage` | endpoint × filter × window | every window asked and how many POs came back |
| `amazon_vendor_remittance` | payment | `payment_number` (the reference your bank sees), `payment_date`, `payment_amount` (0 for a netting run), `remittance_status` (`IN_PROGRESS` / `SUCCESSFUL` / `FAILED`), `line_item_count` vs `lines_stored`, `lines_amount_paid`, `reconciled` (lines sum to the payment, to the cent), `lines_complete` (settled: never re-fetched), `first_seen_at` |
| `amazon_vendor_remittance_lines` | payment × `line_no` | one invoice or deduction applied in that payment. Amazon's `invoice_type` and `description` verbatim, plus our `category` (Trap 14), `agreement_kind` / `agreement_id` (Contra Cogs), `chargeback_type`, `claim_invoice_number` (shortage/price claims), `purchase_order_number` + `fulfillment_center` (inventory invoices; joins `amazon_vendor_po`). Money is signed, deductions negative: `total_amount` (the invoice's face value), `net_amount_paid` (applied in THIS payment) = `amount_paid` + `terms_discount_taken` |
| `amazon_vendor_remittance_coverage` | payment-date window | `payments_returned` vs the API's own `num_of_records`, pages |
| `amazon_vendor_forecast` | generation × program × ASIN × forecast week | `mean_units`, `p70_units`, `p80_units`, `p90_units` (weekly customer demand, no safety stock). **Snapshot**: every generation is kept, so never sum across `forecast_generation_date`. Pick one generation, usually the latest |
| `amazon_vendor_kiosk_weekly` | Sun–Sat week × ASIN | manufacturing view. `contra_cogs_per_unit`, `avg_sales_discount_per_unit`, and the estimates `est_contra_cogs` / `est_sales_discount` (per unit × `shipped_units`); `net_ppm_frac`; shipped / ordered units and revenue; `net_ordered_gms`; `sourceable_roos_frac`, `ultra_fast_track_frac`, `sell_through_frac`; on-hand, unhealthy and aged-90 inventory (last 8 weeks only, NULL before that, Trap 21); `vendor_confirmation_frac`, `received_fill_frac`, `vendor_lead_time_days`, `procurable_oos_frac`, `open_po_units`, `net_received_*`; `glance_views`, `lost_featured_offer_frac`; `customer_returns`. Rates are fractions. **Partial**: rows cover only part of the week's units (Trap 20). The 2-year floor moves forward, so older weeks cannot be added later |
| `amazon_vendor_kiosk_weekly_total` | week | the same metrics, Amazon's account total. Use this for account numbers |
| `amazon_vendor_catalog` | ASIN | `model_number` (your SKU, as you gave it to Amazon), `upc`, `ean`, `parent_asin`, `product_title`, `brand`, `replenishment_category`, `first_seen_week` / `last_seen_week`. A value is never overwritten by a blank or `UNKNOWN` |
| `amazon_vendor_kiosk_coverage` | week | `complete` / `missing`, `asin_rows`, `query_id` |

Every report table stores `report_id` and `last_updated_date` (the report's own
`reportSpecification.lastUpdatedDate`), so any row traces back to the request that produced it.

## Traps / Notes

All verified live from 2026-11-30 on a US vendor account, unless marked *assumed*.

1. **All four reports are available.** Sales (`MANUFACTURING`/`RETAIL`, `SOURCING`/`RETAIL`,
   `MANUFACTURING`/`BUSINESS`), traffic, inventory (`MANUFACTURING`/`RETAIL`) and net PPM all
   returned DONE. The default is `MANUFACTURING`/`RETAIL`: you as the brand owner, with ordered
   and shipped measures.
2. **One DAY report covers at most 15 days.** A longer range is FATAL ("reportPeriod=DAY can only
   have a maximum length of 15 days"). The script asks for 14 at a time.
3. **An unpublished day fails the whole report.** A range that runs past the last published day
   is FATAL "report data for the requested date range is not yet available". You get no short
   pull, even when six of seven days exist. The script drops the last day and asks again, up to
   7 times. It records each dropped day as `not_published`, logs `degraded` and exits 75, and the
   next run asks again. Publication lag: on a Monday, the newest published day was the previous
   Friday, and `lastUpdatedDate` agreed. Hence the default end of `today − 3`. Whether weekend
   days publish on weekends is *assumed* yes, not measured.
4. **Retention floor ≈ 4 years.** `GET_VENDOR_SALES_REPORT` returned data back to mid-December
   four years earlier; older weeks were FATAL "prohibited date range … maximum lookback window"
   (*assumed* rolling, not measured over time). Traffic's own floor was not probed.
   Out-of-range days are recorded `out_of_range`, which `--resume` never re-asks and which does
   not degrade a run on its own. Amazon uses the same "prohibited date range" message for a
   misaligned WEEK range. This script only asks for DAY, so for us it means retention.
5. **Views and programs overlap: never sum them.** `MANUFACTURING` counts your brand's ASINs
   whoever supplied them; `SOURCING` counts what Amazon bought from you; the two shipped-revenue
   figures differ by several percent on the same day. `BUSINESS` is Amazon Business. Whether
   `RETAIL` already includes Business orders is **not verified**: check against the Vendor
   Central UI before combining them. Rows carry their view and program in the key, so they sit
   side by side and never overwrite each other. On one account, `SOURCING` on-hand inventory ran
   far below `MANUFACTURING` for years before converging (*verified 2026-12-21*), for reasons not
   established: use `MANUFACTURING` for on-hand stock, and treat the newest `SOURCING` inventory
   day as provisional.
6. **Reports are dense and reconcile exactly.** Every ASIN in a report gets a row every day of
   that report, zeros included. The per-ASIN sums equalled the aggregate section to the cent.
   The script checks this per day on `shippedUnits` / `glanceViews` /
   `sellableOnHandInventoryUnits`. A gap over 1 % records the day `mismatch` (not complete). A
   report is dense only across the ASINs active in its own window, so the ASIN set differs
   between reports.
7. **createReport throttles hard.** After ~19 creates in 25 minutes, `429`s began (consistent with
   the documented burst of 15 and ~1/minute refill). `net.request` backs off, and
   `warehouse/amazon_vendor.py` adds up to 8 one-minute waits. `getReportDocument` (the
   download) is throttled the same way, so every vendor GET gets the same one-minute waits.
   Reports finish in 1–6 minutes in the evening; late at night Amazon may process them one at a
   time, so a multi-year backfill (hundreds of reports) takes many hours. Keep the machine awake:
   sleep freezes the run and it resumes on wake. On wake the network lags, and a document
   download can retry past its short-lived presigned URL (HTTP 403). The download fetches a fresh
   URL once before failing. Any chunk that still fails is recorded as an error, and a second
   `--resume` run re-asks exactly those days. A full monthly spot check (daily rows vs a
   `reportPeriod=MONTH` request) matched to the cent on ordered revenue and units.
8. **PO history is short and cannot be rebuilt.** The Vendor Orders API returned no PO older than
   about 5 months for any window. Rows here are the only copy past that, so never delete them,
   and alarm if the PO sync stops
   ([AGENTS.md data rule 3](../AGENTS.md#the-data-rules)). The `createdAfter` filter is **not**
   `purchaseOrderDate`: a months-old PO came back for a window starting this month. *Assumed*
   explanation: it filters on when the PO became available to the vendor. There was no 7-day
   window limit; a 30-day and an 11-month window both worked.
9. **PO quantities move after the fact.** `getPurchaseOrders` returns the **current** ordered
   quantity. When Amazon cancels part of a line, usually as it closes the PO, the quantity drops
   and the original is gone from that endpoint. Example: a line ordered at 24, 16 cancelled at
   close, reads 8, yet 24 were received. `getPurchaseOrdersStatus` keeps the history, stored as
   `original_ordered_quantity` / `ordered_quantity` / `cancelled_quantity`. Before this was
   handled, accepted exceeded "ordered" on about 6 % of lines. Pick the quantity that matches the
   question: original (what Amazon asked for), accepted (what you confirmed), or received (what
   arrived).
10. **PO state changes are not filterable.** `changedAfter` catches only Amazon amending a PO's
    contents, not `Acknowledged` → `Closed`. The PO sync therefore refetches every stored PO that
    is not `Closed` and fell outside the window, one `getPurchaseOrder` each. The status endpoint
    can list a few closed POs that the orders endpoint does not; their item statuses are stored
    without a header row.
11. **Brand Analytics and Amazon Ads run through their own scripts**
    ([amazon-brand-analytics.md](amazon-brand-analytics.md), [amazon-ads.md](amazon-ads.md)).
    Brand Analytics needs `SPAPI_BA_ACCOUNT=vendor` when the brand is registered to the vendor
    account.
12. **Units.** POs seen so far are all `Eaches` (unitSize 1). `ordered_eaches` is amount ×
    unitSize when the unit is `Cases`; net cost is stored as given.
13. **Remittance history is one year, and only one year.** `getRemittanceHeaders` refuses a
    `startDate` earlier than a year ago and spans at most 90 days per request (API model
    2026-03-17). The script clamps to 364 days and windows by 90. Rows here are the only copy past a
    year, so never delete them ([AGENTS.md data rule 3](../AGENTS.md#the-data-rules)). A full
    year loads in minutes, and every payment reconciled.
14. **Line categories are derived from Amazon's free text.** Amazon's own `invoice_type` is only
    `Inventory`, `Contra Cogs`, `Chargebacks`, `Distributor returns`, `Amazon Marketing Services`
    or `Others`. The `category` column splits these using the `description` and invoice-number
    conventions seen across a full year:

    | `category` | Rule |
    |---|---|
    | `inventory_invoice` | `Inventory`, amount ≥ 0. Description `PO/FC/`, parsed into `purchase_order_number` and `fulfillment_center` (they matched `amazon_vendor_po` and its `ship_to_party_id`) |
    | `coop` | `Contra Cogs`, `Co-op-<agreement>-<invoice>` or `<n> - Coop Advertising: Agreement ID <agreement>` |
    | `spa` | `Contra Cogs`, `SPA-<agreement>-…` |
    | `damage_allowance` | `Contra Cogs`, `Damage Allowance-<agreement>-…` |
    | `sns_allowance` | `Contra Cogs`, `<n> - SnS Allowance: Agreement ID …` (Subscribe & Save) |
    | `contra_cogs_other` | `Contra Cogs` matching neither format: check the description |
    | `advertising` | `Amazon Marketing Services` (ads billed against payments) |
    | `shortage_claim` / `price_claim` | `Shortage Claim for Invoice - SI…` / `Price Claim …`; the claimed invoice goes in `claim_invoice_number` |
    | `chargeback` | `Chargebacks`; `chargeback_type` = the text before the first comma (`Receiving Accuracy`, `In Full Delivery`) |
    | `vendor_return` | `Distributor returns` |
    | `return_freight` | invoice number contains `RETFREIGHT` |
    | `receivable_provision` | invoice number contains `PROVISION_FOR`. Amazon holds back a provision, then reverses it (`…-R`) in a later payment, so they net out over time |
    | `inventory_other` / `other` | anything else, kept and never dropped |

    A new kind of deduction shows up as `other` or `contra_cogs_other`. Check for those before
    trusting a category total, and extend `categorize()` when one appears.
15. **Co-op agreement IDs are in the data. Agreement terms are not.** `agreement_id` is the number
    in the description; the same ID can appear in both formats. The accrual percentage, the basis
    (receipts or sales) and the dates exist only in Vendor Central > Payments > Co-op. No SP-API
    endpoint or report has them (Amazon's report-type index checked 2026-12-01). For accrual-style
    analysis, keep the terms in the local agreements file
    ([amazon-vendor-agreements.md](amazon-vendor-agreements.md)). Data Kiosk's `contraCogs`
    (vendor-funded contra-COGS per ASIN) is the closest API-side measure of what is accruing.
16. **A deduction can be spread over several payments.** A large co-op invoice may have only a
    small part applied in one payment, and dozens of invoice numbers can appear in more than one
    payment a year. Use `amount_paid` (or `net_amount_paid`) for money; `total_amount` repeats
    the face value on every application. No invoice number appeared twice within one payment.
17. **$0 payments are netting runs, not errors.** Close to half of a year's payments can transfer
    nothing: deductions and provisions cancel the invoices exactly. Their lines still reconcile
    to 0.00. The terms discount (`terms_discount_taken`, code `10075`) is taken on inventory
    invoices and reversed on the claims against them. Deductions use code `10021`, which carries
    no discount.
18. **The forecast is snapshot-only.** `GET_VENDOR_FORECASTING_REPORT` takes no date range and
    returns only the latest generation; past forecasts cannot be requested. A generation this
    script did not store is gone. The generation appears to refresh weekly (*assumed*). A daily
    run re-stores the same generation, which is harmless (an upsert), until Amazon publishes the
    next. **Amazon can republish a stale forecast under a new generation date.** On 2026-12-08 a
    new generation turned out to be the previous one with every `startDate` moved 7 days later:
    every row identical (mean, P70, P80, P90) once each week was shifted back 7 days. The sync
    stores `startDate` verbatim, so this came from Amazon. When this happens, the true weeks are
    those of the earlier generation; a stale generation reads the season a week late. The sync
    detects this (`stale_check`): every compared row identical and at least one non-zero. It
    stores the rows as served and logs `degraded` with a `STALE:` message naming the generation
    it copies.
19. **Data Kiosk query rules.** Each of these was a FATAL or a 400 on 2026-12-01, and the script
    encodes all of them:
    - one query selects ONE view (`manufacturingView` or `sourcingView`);
    - at least one `groupByKey` column is required (totals-only queries fail);
    - `vendorCode` in the group-by disables contra-COGS, sales discount, net PPM, shipped COGS and
      every sourcing metric;
    - forecasting metrics exist only at `DAY` grain (the forecast report covers them instead);
    - weekly inventory metrics exist only for the last 8 weeks, the current week included (Trap 21);
    - `startDate` may be at most 2 years back;
    - `createQuery` refills at about one a minute after a burst, so the script waits out a
      lasting 429 one minute at a time, like `createReport`.
20. **Data Kiosk totals reconcile; ASIN rows do not add up to them.** The `_total` row matched the
    daily reports exactly (shipped units, shipped COGS, glance views), and a year's weekly totals
    summed to the year's report exactly. But the ASIN rows covered only about two thirds of units
    in every year checked: Amazon reports only some ASINs per week. Use
    `amazon_vendor_kiosk_weekly_total` for account numbers, and the ASIN table for mix and ranking.
    `net_ordered_gms` is close to, but not equal to, the daily report's ordered revenue. It is
    *assumed* to be net of cancellations.
21. **Recent-week sourcing metrics settle late, and inventory goes back only 8 weeks.**
    `received_fill_frac` for the newest week reads 0.0, because receipts land after the week
    closes. So the default run re-pulls the trailing 4 weeks. The 8-week limit ("Weekly Inventory
    data is only available for 8 weeks") covers the **whole `productAvailability` group**:
    inventory, `sourceable_roos_frac`, `ultra_fast_track_frac` and `sell_through_frac`. Each
    group was tested on its own against an older week; sourcing, cost, sales and traffic all
    worked. Older weeks are queried without that group, so those columns are NULL there, and
    history for them cannot be rebuilt. The daily inventory report holds inventory history, but
    nothing holds ROOS or fast-track history except this table going forward.
22. **Contra-COGS: Data Kiosk gives a rate, remittance gives the invoices.** Data Kiosk never
    returns the `contraCogs` dollar total (NULL at WEEK and MONTH). It does return
    `contraCogsPerUnit` for every ASIN, so `est_contra_cogs` = per unit × shipped units: the
    accrual-style view of what your allowances cost on what Amazon shipped. The remittance side
    shows what was invoiced. Monthly they drift apart, because one accrues on shipments and the
    other bills on Amazon's agreement cycle (receipts-based, *assumed*); by quarter they tracked
    within a few percent to ~15 %. Use the estimate as the accrual run-rate and remittance as the
    billed truth, and watch the per-unit rate, not just the dollars: it can step up between
    quarters.
23. **The catalog maps ASIN → your SKU.** `amazon_vendor_catalog.model_number` is the SKU you gave
    Amazon (filled for some ASINs only), and `upc` likewise. Amazon blanks some fields on some
    weeks, so a stored value is never overwritten by an empty one.
24. **An ASIN Amazon buys from you can be missing from every analytics report.** One ASIN on
    many received PO lines had no row in sales, traffic, inventory, net PPM, forecast, Data Kiosk
    or the catalog, and Amazon's own report totals excluded it too (every day still reconciled
    per ASIN to the aggregate). The likely cause is that Amazon's catalog assigns the ASIN to
    another vendor code or brand for reporting (*assumed*; confirm in Vendor Central). Vendor
    sales and glance views then understate by that product. To catch one, list PO ASINs that
    never appear in sales:
    `SELECT asin, SUM(ordered_quantity) FROM amazon_vendor_po_items WHERE asin NOT IN
    (SELECT DISTINCT asin FROM amazon_vendor_sales_daily) GROUP BY asin;`

## Status

| `sync_log` platform | Written by |
|---|---|
| `amazon_vendor_sales`, `amazon_vendor_traffic`, `amazon_vendor_inventory`, `amazon_vendor_net_ppm` | `amazon_vendor_sync.py`, one row per report family per run |
| `amazon_vendor_po` | `amazon_vendor_po_sync.py` |
| `amazon_vendor_remittance` | `amazon_vendor_remittance_sync.py` |
| `amazon_vendor_forecast` | `amazon_vendor_forecast_sync.py` |
| `amazon_vendor_kiosk` | `amazon_vendor_kiosk_sync.py` |

`amazon_vendor_sync.py`, per family: **`error`** if any request raised (an HTTP error, a timeout
after 45 min, a FATAL we do not recognize); **`degraded`** if any asked day came back
`not_published`, `missing`, `mismatch` or `cancelled`, or nothing was written; otherwise **`ok`**.
`out_of_range` days are named in the message but do not degrade a run. The message names the
window, the view and per-status day ranges. Exit codes: 1 on any `error`, **75** on `degraded`
(0 with `--allow-partial`), else 0. The `pipeline.example.json` step sets `tolerate_pause`.

`amazon_vendor_po_sync.py`: **`ok`** when any PO came back, **`degraded`** when none did (exit 1).
An active vendor gets POs weekly, so an empty 60-day answer is far likelier a broken pull than a
quiet spell. **`error`** on an exception (exit 1).

`amazon_vendor_remittance_sync.py`: **`ok`** when payments came back and every payment whose
lines were fetched reconciled. **`degraded`** (exit 1) when the window held no payments (vendors
are typically paid several times a week) or any payment's lines do not sum to it. That payment is
stored with `reconciled = 0` and its id is named in the message; it is re-fetched next run.
**`error`** on an exception (exit 1).

`amazon_vendor_forecast_sync.py`: **`ok`** when the report returned forecast rows (a generation
already stored counts: it is refreshed, and the message says so). **`degraded`** (exit 0) when
the generation is the previous one moved forward in time (Trap 18): rows are stored, the message
starts `STALE:`, and `warehouse_health` ages it like any `degraded`. **`degraded`** (exit 1) when
the document holds no rows. **`error`** (exit 1) on a FATAL report, a timeout, or a row missing
its key.

`amazon_vendor_kiosk_sync.py`: **`ok`** when every week asked for came back. **`degraded`** when
any week was absent from the document. The week is recorded `missing` and the script exits
**75** (a publication pause: the trailing re-pull asks again; the pipeline step sets
`tolerate_pause`). **`error`** (exit 1) on a FATAL query (the message carries Amazon's reason), a
timeout or an HTTP error. A failed query stops the run; weeks already stored stay stored.

Health defaults (`warehouse_health.py`): all eight platforms on the daily cadence, plus a
freshness check on `MAX(date)` of `amazon_vendor_sales_daily_total` (6 days: the 3-day lag plus a
missed publication). They stay quiet until each platform has logged once.

## Tests

- `tests/test_amazon_vendor_sync.py`: the vendor token is the only refresh token sent; a token
  failure does not echo the body; FATAL reasons classified (not yet available / out of range /
  other); gunzip by magic bytes; 14-day newest-first chunking that never bridges a gap; row
  shaping (money + currency, NULL for unreported measures, mixed-currency guard); per-day
  verdicts (complete / missing / mismatch); delete-then-insert of a re-pulled day; views stored
  side by side; step-back on an unpublished day; out-of-range settling; one failing family not
  sinking another; timeout; `--resume`; dry run making no requests; status and exit codes.
- `tests/test_amazon_vendor_po_sync.py`: header/line shaping (ship window, Cases → eaches, net
  cost roll-up); original / current / cancelled quantities; accepted falling back to detail rows;
  `nextToken` paging and its runaway guard; created/changed dedupe; refetching an open PO outside
  the window; an amended PO dropping a line; `first_seen_at` surviving; `degraded` on an empty
  answer; column migration; dry run making no calls.
- `tests/test_amazon_vendor_remittance_sync.py`: categorisation (both agreement formats, claims
  with the claimed invoice, chargebacks, vendor returns, advertising, freight, provisions, PO/FC
  on inventory invoices, unknown text kept as `other`); header and line shaping with breakdowns;
  reconciliation, including a $0 netting payment; an unreconciled payment degrading and being
  re-fetched; settled payments skipped while IN_PROGRESS ones are re-fetched; `--refetch-lines`;
  wholesale line replacement; `first_seen_at` surviving; paging at both levels and the runaway
  guard; ≤ 90-day contiguous windows; whole-day window parameters; coverage; column migration
  (a semicolon in a DDL comment no longer stops it); dry run making no calls; missing env.
- `tests/test_amazon_vendor_forecast_sync.py`: the report requested with `sellingProgram` and no
  date range (and `create_report` omitting the range when given none); row shaping; generations
  kept side by side; re-storing a generation upserting without duplicates; a row missing its key
  refused; the stale check (a shifted copy flagged; a real refresh, flat demand, all-zero
  overlap, a first generation and another program not flagged); `degraded` with exit 0 on a
  stale generation, rows still stored; `degraded` on an empty document; `error` on FATAL; dry run
  requesting nothing.
- `tests/test_amazon_vendor_kiosk_sync.py`: the query shape (one view, no `vendorCode`, no
  forecasting, WEEK grain); metric shaping and the per-unit × units estimates; NULL (not 0) for
  absent metrics; `UNKNOWN` / blank catalog values never overwriting stored ones; Sun–Sat weeks
  and the 3-day lag; ≤ 13-week chunks that never bridge a gap or straddle the 8-week inventory
  boundary; inventory fields dropped for older weeks; a missing week recorded `missing`; a
  re-pulled week replacing its rows; `createQuery` waiting out a lasting 429; DONE without a
  document = no data; FATAL carrying the error document; column migration; dry run submitting
  nothing.
- `tests/test_vendor_agreements.py`: see [amazon-vendor-agreements.md](amazon-vendor-agreements.md).
