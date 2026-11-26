# Using the warehouse: a guide for AI assistants

You are an assistant that has been given this warehouse, either through the MCP server
(`ecommerce-warehouse`) or through a shell in this repo, and someone wants a question about
their business answered from real data. This page is how to do that without producing a
plausible-looking wrong number.

Pick the right guide first:

| You are... | Read |
|---|---|
| Answering questions from the data (this page) | `docs/agent-guide.md` |
| Finding which table holds something | [data-dictionary.md](data-dictionary.md) |
| Changing code or adding a connector | [AGENTS.md](../AGENTS.md) |
| Setting this up for someone for the first time | [SETUP_AGENT.md](../SETUP_AGENT.md) |
| Changing or adding documentation | [maintaining-docs.md](maintaining-docs.md) |
| Checking that scheduled syncs are healthy | [health.md](health.md) |

## How the pieces fit

```
connectors (run_sync.py, <platform>_sync.py)  ->  warehouse.db (SQLite)  ->  server.py  ->  you
        they write                                   one file                 read-only
```

- The database is opened `mode=ro` for every MCP call. You cannot change it through the
  tools, and you should not try to.
- Every platform is optional. A table that does not exist (`no such table`) usually means
  that connector has never run against this warehouse, not that the data is zero. The
  [data dictionary](data-dictionary.md) names the script that creates each table.
- Data arrives on a schedule, so it is only as fresh as the last successful run.

## The first minute

Do these in order before you quote a single figure.

1. **Check freshness.** Call `last_sync_status` (or `SELECT * FROM sync_log ORDER BY started_at
   DESC LIMIT 20`). It returns the latest run per platform: `status` is `ok` (delivered data),
   `degraded` (paused on an upstream fault, or ran and got nothing) or `error` (ours: a crash,
   bad credentials, a schema problem). Read `message`: a partial run says what it covered.
   If the platform you need is `degraded`, `error`, or has not run lately, say so in your
   answer instead of treating the numbers as final. Timestamps in `sync_log` are UTC.
2. **Find the table.** Look in the [data dictionary](data-dictionary.md), or narrow
   `list_tables` rather than calling it bare: `list_tables(table_pattern="shopify",
   include_columns=false)`. A full dump costs thousands of tokens on a mature warehouse.
3. **Read the platform page** for any table you have not used before. Its Tables, Notes and
   Traps sections hold the definitional differences that make a correct-looking query wrong.
4. **Check what range you actually have** before you ask for a period:
   `SELECT MIN(date), MAX(date), COUNT(*) FROM ad_metrics WHERE platform = 'meta'`.
5. **Start small.** Aggregate or `LIMIT` first, look at the rows, then widen.
6. **Cross-check one number** against a second source (another table, or the platform's own
   dashboard) when the answer matters, and say that you did.

## The tools

All seven are read-only and return JSON text. Over `--http` a column named in
`_REMOTE_DENIED_COLUMNS` (in `server.py`; it ships empty) is unreadable even through joins and
aliases. If a query is refused for that reason, do not try to route around it.

| Tool | Use it for | Behaviour worth knowing |
|---|---|---|
| `last_sync_status()` | Freshness; first thing to check when something looks stale or empty | Latest `sync_log` row per platform, ordered by `started_at` then `id`. `last_run` is the run's `finished_at` |
| `list_tables(table_pattern, include_columns)` | Schema discovery | Substring match, case-insensitive; a `%` anywhere makes it a raw `LIKE`. **Includes views.** Column names only, no types. No match returns a hint to call it bare |
| `run_sql(query)` | Anything the rollups do not answer | `SELECT` or `WITH` only, **one statement** (a trailing `;` is fine). The query must *begin* with `select` or `with`: a leading comment or `(` is refused. 1000-row cap with a truncation notice. 45 s wall-clock budget, then it is cancelled with an error telling you to narrow it. Failures come back as `SQL error: ...` text, not exceptions |
| `spend_summary(start_date, end_date)` | Spend, revenue, clicks, impressions, conversions and ROAS per ad platform | From `ad_metrics`. Dates are inclusive `YYYY-MM-DD` text. `roas` is `revenue / spend`, `NULL` at zero spend. Plain sums, no currency conversion |
| `top_campaigns(start_date, end_date, limit=15)` | Biggest spenders | Grouped by platform + `campaign_id`, highest spend first |
| `sales_summary(start_date, end_date)` | Orders, units and sales per commerce platform | From `orders`: `orders` is a distinct `order_id` count, `units` is `SUM(quantity)`, `sales` is `SUM(total)`, filtered on `order_date`. No status filter and no currency conversion: see the grain notes below |
| `product_lookup(identifier)` | Translate a product id across channels | Accepts a SKU (any spelling), ASIN, TikTok Shop product id, Shopify product or variant id, or GA4 item id. Returns exact matches, the SKUs they resolve to, every channel's ids for them, and live Shopify variants. Title-only matches come back separately as `same_style_fuzzy` or `candidates`: verify before treating them as the same product. Needs `product_xref` (built by `catalog_sync.py`) |

Two more things you can do inside `run_sql` that `list_tables` cannot:

```sql
-- column types and primary-key position (0 = not part of the key)
SELECT name, type, pk FROM pragma_table_info('orders');
-- every table and view, cheap
SELECT name, type FROM sqlite_master WHERE type IN ('table','view') ORDER BY name;
```

Dates are `TEXT` in ISO form (`2026-11-25`), so `BETWEEN '2026-11-01' AND '2026-11-30'`,
`date('now','-7 day')` and string comparison all work. SQLite window functions are available.

If the server was started with `WAREHOUSE_MCP_ENABLE_WRITES=1` you will also see seven Google
Sheets / Apps Script tools. They edit external Google files, not the warehouse. Do not call
them unless the user asked for exactly that; see [google-sheets.md](google-sheets.md).

## The core tables and their grain

Most questions touch these. Everything else is in the [data dictionary](data-dictionary.md).

**`ad_metrics`**: one row per `platform`, `account_id`, `campaign_id`, `date`.
- `platform` is `google`, `meta` or `amazon` from `run_sync.py`, plus `tiktok` rows that
  `reacher_sync.py` mirrors from GMV Max ads (only days with non-zero spend or revenue).
- `spend` is in the account's currency (`currency` column). `revenue` is what *that platform*
  claims credit for, on its own attribution window.
- The extended columns are `NULL` where a platform does not offer them: `reach`,
  `link_clicks`, `add_to_carts`, `checkouts`, `landing_page_views` (Meta);
  `all_conversions` and the `search_*` share columns (Google). The Google share columns are
  ratios from 0 to 1. A `NULL` impression share on a non-auction campaign type is correct;
  a `0.0` on Search or Shopping is a real zero.

**`orders`**: one row per `platform`, `order_id`, `sku`. **The grain is not the same on every
platform**, which is the most common reason a cross-platform product query goes wrong.

| `platform` | Grain and quirks |
|---|---|
| `shopify` | One row per order + SKU (duplicate-SKU lines are summed). **No status filter at sync**: paid, pending, refunded, voided and cancelled orders all land, and refunds are not netted out of `total`. `status` is Shopify's financial status. `order_date` is the **UTC** calendar date. Only the first 50 line items per order are fetched. `total` excludes shipping and tax and is **not net of every discount**. Read [shopify.md](shopify.md#notes) before reporting revenue |
| `tiktok` | One row per order + SKU. `is_sample = 1` rows are affiliate sample sendouts (with `creator` / `creator_id`), not sales. `total` already nets both seller and platform discounts; net sales is `total + platform_discount`. `seller_discount` and `platform_discount` are `NULL` when not captured, never 0. The `tiktok_weekly_product` view applies these rules for you: see [tiktok-shop.md](tiktok-shop.md) |
| `amazon` | **Order-level, not line-level**: `sku` is the empty string and `quantity` is shipped + unshipped for the whole order. You cannot get product-level retail sales from `orders`. Use the Amazon traffic, economics and inventory tables ([amazon-seller.md](amazon-seller.md)) |

**Shopify side tables** join on `order_id` where `orders.platform = 'shopify'`:
`shopify_order_discounts` (which discount explains the gap from list price; not every row is
marketing), `shopify_order_customers` (customer id, **empty until the app has the
`read_customers` scope**, so empty means "scope not granted", never "no customers"),
`shopify_order_tags` and `shopify_order_tag_coverage` (an order with no coverage row has
*unknown* tags, so an exclusion like "drop orders tagged test" is only complete for orders that
have one).

**`sync_log`**: `platform`, `started_at`, `finished_at`, `rows_written`, `status`, `message`.

## Rules for a correct answer

These are the data rules from [AGENTS.md](../AGENTS.md#the-data-rules), restated for the moment
you are writing SQL.

1. **Average ratios, never sum them.** Impression share, CTR, conversion rate. Derive ROAS
   from sums, not from per-row ratios:
   ```sql
   SELECT platform, ROUND(SUM(spend),2) AS spend,
          ROUND(SUM(revenue) / NULLIF(SUM(spend),0), 2) AS roas
   FROM ad_metrics WHERE date BETWEEN '2026-11-01' AND '2026-11-14' GROUP BY platform;
   ```
2. **Never add revenue across ad platforms.** Google, Meta, Amazon and TikTok each report
   revenue they claim, and the claims overlap each other and the order feed. Ad revenue belongs
   inside that platform's own ROAS. Total sales come from `orders`, and even then only for the
   platforms whose grain you understand (above).
3. **Money has a currency.** Group by `currency` or filter to one before you `SUM`.
   ```sql
   SELECT platform, currency, ROUND(SUM(total),2) AS sales
   FROM orders WHERE order_date >= date('now','-30 day') GROUP BY platform, currency;
   ```
4. **Look at a status column's distribution before you filter on it.** It may not mean what its
   name suggests, and a filter that looks right can select all of an old period and none of a
   recent one.
   ```sql
   SELECT platform, status, COUNT(*) AS n, MIN(order_date) AS first_day, MAX(order_date) AS last_day
   FROM orders GROUP BY platform, status ORDER BY platform, n DESC;
   ```
5. **Know the grain, and deduplicate by the physical thing.** The same stock pool can appear
   under several SKU aliases and one product under several variant ids. Summing those rows
   overstates by tens of percent. When the data dictionary shows a view for a topic, prefer it.
6. **A just-closed period is often not published yet.** A week pulled the morning after it
   ends can be six days of data, 10 to 20 percent light, with nothing visibly wrong. Check
   `MAX(date)` and any `*_coverage` table, and say that the latest period may be partial.
7. **Empty is not zero.** An empty result can mean outside the platform's retention floor, a
   missing API scope, a connector that never ran, or a report that omits entities with no
   activity. Check `sync_log` and the relevant coverage table before reporting "no activity".
8. **`NULL` is not 0.** `NULL` means not captured or not applicable. Do not coalesce it to zero
   in an average or a sum without saying so.
9. **Snapshots are states, not flows.** Tables whose key includes `snapshot_date` or
   `observed_date` record the state on that day. "Current" is the latest snapshot per key, and a
   stock level is never summed across dates.
   ```sql
   SELECT sku, fulfillable FROM amazon_inventory
   WHERE snapshot_date = (SELECT MAX(snapshot_date) FROM amazon_inventory);
   ```
10. **Percent versus fraction differs between sibling reports.** One report returns `14.29`
    where its neighbour returns `0.1429` for the same kind of quantity. Check the column's unit
    on its platform page before comparing two tables.
11. **Time zones are not uniform.** Shopify's `order_date` is the UTC calendar date, so orders
    near midnight can land a day off compared with Shopify's own reports. Check the page before
    comparing day by day against another source.
12. **Filter on the data's own date, not `synced_at`.** `synced_at` is when we wrote the row.

## Which table answers which question

| Question | Start with | Page |
|---|---|---|
| What did we spend and earn on ads, by platform? | `spend_summary`, `ad_metrics` | [README](../README.md#mcp-tools) |
| Which campaigns spent the most? | `top_campaigns` | [README](../README.md#mcp-tools) |
| Sales by platform | `sales_summary`, `orders` (mind the grain) | [shopify.md](shopify.md), [tiktok-shop.md](tiktok-shop.md) |
| What is this product called on other channels? | `product_lookup`, `product_xref` | [catalog.md](catalog.md) |
| What search terms drive paid results? | `google_search_terms`, `amazon_ad_search_terms` | [google-ads.md](google-ads.md), [amazon-ads.md](amazon-ads.md) |
| What do customers search for on the market as a whole? | `amazon_ba_search_terms`, `amazon_sqp`, `amazon_search_term_monthly` | [amazon-brand-analytics.md](amazon-brand-analytics.md) |
| Organic search performance | `search_console_queries`, `search_console_pages` | [search-console.md](search-console.md) |
| Site funnel, landing pages, product views | `ga_metrics`, `ga_landing_pages`, `ga_products` | [ga4.md](ga4.md) |
| Shopping feed health and competitiveness | `gmc_product_status`, `gmc_price_competitiveness`, `gmc_best_sellers` | [merchant-center.md](merchant-center.md) |
| Inventory | `amazon_inventory`, `amazon_awd_inventory`, `flexport_inventory`, `tiktok_fbt_inventory`, `purple_dot_waitlist_inventory` (all snapshots) | per-platform pages |
| Returns | `amazon_returns`, `flexport_returns` | [amazon-seller.md](amazon-seller.md), [flexport.md](flexport.md) |
| Fees, margin, net sales | `amazon_economics`, `amazon_fee_preview`, `tiktok_settlements`, `tiktok_weekly_product`, `flexport_order_costs` | [amazon-seller.md](amazon-seller.md), [tiktok-shop.md](tiktok-shop.md), [flexport.md](flexport.md) |
| Which discount codes drove sales? | `shopify_order_discounts` | [shopify.md](shopify.md) |
| Customers, repeat rate, cohorts | `shopify_order_customers`, `shopify_customers` (no PII stored) | [shopify.md](shopify.md) |
| Email and SMS | `klaviyo_campaigns`, `klaviyo_flows`, `klaviyo_attributed_daily`, `postscript_*` | [klaviyo.md](klaviyo.md), [postscript.md](postscript.md) |
| Creators, affiliate, samples | `reacher_*`, `tiktok_affiliate_*`, `tiktok_creator_marketplace` | [reacher.md](reacher.md), [tiktok-shop.md](tiktok-shop.md) |
| TikTok videos and LIVE | `tiktok_shop_videos`, `tiktok_shop_lives` | [tiktok-shop.md](tiktok-shop.md) |
| On-site search and collection placement | `algolia_*`, `collection_placement` | [algolia.md](algolia.md) |
| Pre-orders and waitlists | `purple_dot_*` | [purple-dot.md](purple-dot.md) |
| Factory and production status | `factory_production_status` | [factory-production.md](factory-production.md) |
| Is the data fresh, is anything broken? | `last_sync_status`, then `python warehouse_health.py` | [health.md](health.md) |

## What you may and may not do

**Fine without asking:** the seven read-only tools; reading code, docs and tests; and, when you
have a shell, the read-only commands `python warehouse_health.py`, `python env_check.py`
(prints key names and `set` / `empty` / `missing`, never a value), `python pipeline_runner.py
daily --dry-run` and `python health_alerts.py --dry-run`.

**Ask first, every time:**
- Running a sync (`run_sync.py`, any `<platform>_sync.py`). It writes to the database, uses API
  quota, and SQLite allows one writer at a time, so it can stall a scheduled run.
- Anything write-capable on a live account: the `*_mutate.py` scripts, `tiktok_promotions.py`,
  `reacher_sample_limits.py`, the label and promotion exports. They are dry runs unless given
  `--execute` / `--apply`; do not add that flag on your own initiative.
- Enabling `WAREHOUSE_MCP_ENABLE_WRITES`, or widening `--http` beyond loopback.

**Never:**
- Run `python run_sync.py --sample` against a real warehouse. It writes synthetic rows into
  `ad_metrics` and `orders` under the real platform names and contaminates them. It is for a
  scratch database only (set `WAREHOUSE_DB` to a throwaway path first).
- Read, print or repeat `.env` or any secret, or ask the user to paste one. See the rules in
  [SETUP_AGENT.md](../SETUP_AGENT.md#rules-that-override-everything-else).
- Delete or overwrite `warehouse.db`. Inventory, rank, price and placement snapshots cannot be
  re-pulled.
- Try to reconstruct individuals. The warehouse stores no email, name, phone or address by
  design; do not go looking for a way around that.

## When a number looks wrong

| Symptom | Likely cause | Check |
|---|---|---|
| Empty result | Outside retention; scope missing; connector never ran; entity had no activity and the report omits it | `last_sync_status`, the platform page's retention floor, any `*_coverage` table |
| `no such table: x` | The script that creates `x` has not run on this warehouse | [data-dictionary.md](data-dictionary.md) names the writer |
| Total too low | Partial recent period; unconfigured platform; wrong date column | `MAX(date)`, `sync_log`, the status distribution |
| Total too high | Duplicate identifiers (SKU aliases, variant ids); summing across snapshot dates; summing ratios; mixed currencies | Group by the physical key; look at `currency` |
| Does not match the platform's own UI | A real definitional difference (attribution window, net versus gross, UTC versus local date) | The page's Notes. Many "bugs" here are differences worth documenting |
| A rate looks absurd | Percent versus fraction, or a summed ratio | The column's unit on its page |
| Query cancelled after 45 s | Unindexed scan or accidental cross join | Add a `WHERE` on `date`, a `LIMIT`, or pre-aggregate |
| Server reads an empty database while syncs seem fine | `WAREHOUSE_DB` differs between the sync side and the server | Set it the same way for both |
| `degraded` for days | An upstream pause that escalates to ERROR after 7 days with no `ok` run | [health.md](health.md) |

## Writing the answer

- State the **date range** and the **tables** you used, and show the SQL when it is not obvious.
- Say what is **measured** and what you **assumed**. "Verified against the platform's own
  dashboard on 2026-11-25" and "assumed, not checked" are different claims.
- Name the **caveats that change the conclusion**: a partial latest period, revenue that is not
  net of discounts, mixed currencies, a degraded feed.
- Do not present a sum of platform-reported ad revenue as a total.
- Keep personal data out of the answer unless the user needs it.

## When you learn something new

If you find a trap, confirm a definition, measure a retention floor or catch a number that was
wrong, **write it down in the page that owns the subject** (`docs/<platform>.md`, Notes or
Traps), in the same change as anything you modified, with the date and whether you verified it or
assumed it. The next agent has none of your context. If you can only read (for example you have
the MCP tools and no repo access), give the user the exact text and the page it belongs in.
The full procedure is in [maintaining-docs.md](maintaining-docs.md).
