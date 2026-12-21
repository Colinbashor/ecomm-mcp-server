# Data dictionary: every table and view, who writes it, where it is documented

A lookup for "which table answers this, which script fills it, and which page tells me its traps". It covers all 163 tables and views that the code creates (162 tables, 1 view), grouped the way [the README](../README.md#connectors-by-platform) groups platforms.

It is an **index, not a description of columns.** Column lists change, so get them live with the MCP tool `list_tables(table_pattern="google")`, or `PRAGMA table_info(<table>)` in `run_sql`. What a column *means*, and how it misleads you, is on the platform page linked at the top of each group.

> **Maintained by hand.** Generated from the `CREATE TABLE` / `CREATE VIEW` statements in the code on 2026-11-25 (HEAD `c84d88d`). The *Key* and *Time column* values were extracted mechanically from those statements, so treat them as a strong hint and confirm with `list_tables` before relying on an unusual one. If you add, rename or drop a table, update this file in the same commit ([maintaining-docs.md](maintaining-docs.md)).

## How to read the columns

| Column | Meaning |
|---|---|
| **Written by** | The script that creates and fills the table. A table that does not exist yet (`no such table`) means that script has never run against this warehouse. |
| **Key** | The primary key, i.e. the grain: one row per combination of these columns. Aggregating above that grain is your job; double-counting across it is the usual mistake. |
| **Time column** | The column to filter on when the question is about *when something happened*. Never use `synced_at` for that: it is when we wrote the row. `—` means no obvious one, or the table is a current-state dimension. |
| **Kind** | Blank for an ordinary fact or dimension table. See the legend below. |

| Kind | What it is | What to do with it |
|---|---|---|
| **snapshot** | A point-in-time capture (the key contains `snapshot_date` or `observed_date`). The source API only exposes *current* state, so history exists only because a scheduled run stored it ([AGENTS.md rule 3](../AGENTS.md#the-data-rules)). | "Current" means `MAX(snapshot_date)` per key. Never sum a stock level across dates. A missed day is a permanent gap. Never delete rows. |
| **coverage** | Records what was *requested* and what came back, so "no rows" can be told from "never asked" ([rule 6](../AGENTS.md#the-data-rules)). | Check it before concluding an entity had no activity. Do not report on it as business data. |
| **state** | A resume cursor or alert state for a script. | Implementation detail. Not business data. |
| **log** | Run or walk bookkeeping. | Use `sync_log` (or the `last_sync_status` tool) to judge freshness. |
| **view** | Derived by a script on every run. | Prefer it over the tables it reads when its page says so. It has no stored key. |

The kind labels come from the table's name and key only. Some other tables are also point-in-time or cumulative without saying so in their key (for example `postscript_keywords_daily` stores a *cumulative* trigger count per snapshot date). The platform page is the authority.

## Core shared tables

Page: [README](../README.md#syncing-real-data), [shopify.md](shopify.md). The tables every question starts from. `ad_metrics` is one row per platform/account/campaign/day (`google`, `meta`, `amazon`, plus `tiktok` rows mirrored from Reacher's GMV Max ads); `orders` is commerce orders for `shopify`, `tiktok` and `amazon` (grain differs by platform: see [agent-guide.md](agent-guide.md#the-core-tables-and-their-grain)); `sync_log` is the run history behind the `last_sync_status` tool.

| Table | Written by | Key | Time column | Kind |
|---|---|---|---|---|
| `ad_metrics` | core ads connectors via `run_sync.py`; `reacher_sync.py` (the `tiktok` rows) | `platform`, `account_id`, `campaign_id`, `date` | `date` |  |
| `orders` | core connectors via `run_sync.py` | `platform`, `order_id`, `sku` | `order_date` |  |
| `shopify_order_customers` | `warehouse/connectors/shopify.py` via `run_sync.py` | `order_id` | `order_date` |  |
| `shopify_order_discounts` | `warehouse/connectors/shopify.py` via `run_sync.py` | `order_id`, `sku`, `kind`, `code` | `order_date` |  |
| `shopify_order_tag_coverage` | `warehouse/connectors/shopify.py` via `run_sync.py` | `order_id` | `order_date` | coverage |
| `shopify_order_tags` | `warehouse/connectors/shopify.py` via `run_sync.py` | `order_id`, `tag` | `order_date` |  |
| `sync_log` | every script (`db.log_sync`) | `id` | — | log |

## Google Ads

Page: [google-ads.md](google-ads.md). Beyond campaign totals in `ad_metrics`: search terms, keywords, Shopping/PMax demand, devices, conversion actions, paid-vs-organic, and day-stamped snapshots of campaign and asset-group structure.

| Table | Written by | Key | Time column | Kind |
|---|---|---|---|---|
| `google_asset_group_assets` | `google_ads_structure_sync.py` | `snapshot_date`, `account_id`, `asset_group_id`, `field_type`, `status` | `snapshot_date` | snapshot |
| `google_asset_group_listing_filters` | `google_ads_structure_sync.py` | `snapshot_date`, `account_id`, `asset_group_id`, `filter_id` | `snapshot_date` | snapshot |
| `google_asset_groups` | `google_ads_structure_sync.py` | `snapshot_date`, `account_id`, `asset_group_id` | `snapshot_date` | snapshot |
| `google_campaign_devices` | `google_ads_detail_sync.py` | `account_id`, `date`, `campaign_id`, `device` | `date` |  |
| `google_campaigns` | `google_ads_structure_sync.py` | `snapshot_date`, `account_id`, `campaign_id` | `snapshot_date` | snapshot |
| `google_conversion_actions` | `google_ads_structure_sync.py` | `snapshot_date`, `account_id`, `conversion_action_id` | `snapshot_date` | snapshot |
| `google_conversion_actions_daily` | `google_ads_detail_sync.py` | `account_id`, `date`, `campaign_id`, `conversion_action` | `date` |  |
| `google_keywords` | `google_ads_detail_sync.py` | `account_id`, `date`, `campaign_id`, `ad_group_id`, `criterion_id` | `date` |  |
| `google_paid_organic` | `google_ads_detail_sync.py` | `account_id`, `date`, `campaign_id`, `ad_group_id`, `search_term` | `date` |  |
| `google_pmax_search_themes` | `google_ads_detail_sync.py` | `account_id`, `window_start`, `window_end`, `campaign_id`, `insight_id` | `window_start` |  |
| `google_search_terms` | `google_ads_detail_sync.py` | `account_id`, `date`, `campaign_id`, `ad_group_id`, `search_term` | `date` |  |
| `google_shopping_products` | `google_ads_detail_sync.py` | `account_id`, `date`, `campaign_id`, `product_item_id` | `date` |  |

## Google Analytics 4

Page: [ga4.md](ga4.md). Channel funnel metrics, product performance, landing pages (per URL and bucketed), Meta paid/organic split, new-vs-returning.

| Table | Written by | Key | Time column | Kind |
|---|---|---|---|---|
| `ga_campaign_ntb` | `ga4_sync.py` | `property_id`, `date`, `campaign_name`, `visitor_type` | `date` |  |
| `ga_collection_meta` | `ga4_sync.py` | `property_id`, `date`, `landing_page`, `meta_class` | `date` |  |
| `ga_landing_bucket_meta` | `ga4_sync.py` | `property_id`, `date`, `bucket`, `meta_class` | `date` |  |
| `ga_landing_buckets` | `ga4_sync.py` | `property_id`, `date`, `bucket` | `date` |  |
| `ga_landing_pages` | `ga4_sync.py` | `property_id`, `date`, `landing_page` | `date` |  |
| `ga_metrics` | `ga4_sync.py` | `property_id`, `date`, `channel` | `date` |  |
| `ga_products` | `ga4_sync.py` | `property_id`, `date`, `item_id` | `date` |  |

## Google Merchant Center

Page: [merchant-center.md](merchant-center.md). Feed performance, price competitiveness, best-sellers, competitive visibility, product status and issues.

| Table | Written by | Key | Time column | Kind |
|---|---|---|---|---|
| `gmc_account_performance` | `merchant_center_sync.py` | `date` | `date` |  |
| `gmc_best_seller_brands` | `merchant_center_sync.py` | `report_date`, `report_granularity`, `report_country_code`, `report_category_id`, `rank` | `report_date` |  |
| `gmc_best_seller_coverage` | `merchant_center_sync.py` | `report_granularity`, `report_country_code`, `report_date` | `report_date` | coverage |
| `gmc_best_sellers` | `merchant_center_sync.py` | `report_date`, `report_granularity`, `report_country_code`, `report_category_id`, `rank` | `report_date` |  |
| `gmc_competitive_visibility` | `merchant_center_sync.py` | `date`, `report_country_code`, `report_category_id`, `traffic_source`, `domain` | `date` |  |
| `gmc_price_competitiveness` | `merchant_center_sync.py` | `snapshot_date`, `gmc_id`, `report_country_code` | `snapshot_date` | snapshot |
| `gmc_product_issues` | `merchant_center_sync.py` | `gmc_id`, `issue_code` | — |  |
| `gmc_product_performance` | `merchant_center_sync.py` | `date`, `marketing_method`, `customer_country_code`, `offer_id` | `date` |  |
| `gmc_product_status` | `merchant_center_sync.py` | `gmc_id` | — |  |

## Google Search Console

Page: [search-console.md](search-console.md). Organic search clicks, impressions and position by query and landing page.

| Table | Written by | Key | Time column | Kind |
|---|---|---|---|---|
| `search_console_coverage` | `search_console_sync.py` | `date`, `site`, `grain` | `date` | coverage |
| `search_console_daily` | `search_console_sync.py` | `date`, `site`, `search_type` | `date` |  |
| `search_console_pages` | `search_console_sync.py` | `date`, `site`, `page`, `search_type` | `date` |  |
| `search_console_queries` | `search_console_sync.py` | `date`, `site`, `query`, `device`, `search_type` | `date` |  |
| `search_console_query_pages` | `search_console_sync.py` | `date`, `site`, `query`, `page`, `search_type` | `date` |  |

## Meta Ads

Page: [meta-ads.md](meta-ads.md). Ad-, creative- and video-level detail and the ad-set funnel stage (derived from targeting).

| Table | Written by | Key | Time column | Kind |
|---|---|---|---|---|
| `meta_ad_creatives` | `meta_ads_detail_sync.py` | `ad_id` | — |  |
| `meta_ad_daily` | `meta_ads_detail_sync.py` | `account_id`, `date`, `ad_id` | `date` |  |
| `meta_ad_videos` | `meta_ads_detail_sync.py` | `video_id` | — |  |
| `meta_adset_funnel` | `meta_ads_detail_sync.py` | `adset_id`, `observed_date` | `observed_date` | snapshot |

## Amazon Advertising

Page: [amazon-ads.md](amazon-ads.md). Per-ASIN, keyword/target and search-term ad performance, the account's change history (`amazon_ads_history_*`), and daily snapshots of its structure and of Amazon's own bid and budget recommendations. Snapshot tables are current state only: never delete their rows.

| Table | Written by | Key | Time column | Kind |
|---|---|---|---|---|
| `amazon_ad_products` | `amazon_ads_detail_sync.py` | `account_id`, `date`, `campaign_id`, `ad_group_id`, `asin` | `date` |  |
| `amazon_ad_search_terms` | `amazon_ads_detail_sync.py` | `account_id`, `date`, `campaign_id`, `ad_group_id`, `search_term` | `date` |  |
| `amazon_ad_targeting` | `amazon_ads_detail_sync.py` | `account_id`, `date`, `campaign_id`, `ad_group_id`, `targeting` | `date` |  |
| `amazon_ads_ad_groups_snapshot` | `amazon_ads_structure_sync.py` | `account_id`, `snapshot_date`, `ad_product`, `ad_group_id` | `snapshot_date` | snapshot |
| `amazon_ads_bid_recs_snapshot` | `amazon_ads_structure_sync.py` | `account_id`, `snapshot_date`, `campaign_id`, `ad_group_id`, `expression_type`, `expression_value`, `theme` | `snapshot_date` | snapshot |
| `amazon_ads_budget_recs_snapshot` | `amazon_ads_structure_sync.py` | `account_id`, `snapshot_date`, `campaign_id` | `snapshot_date` | snapshot |
| `amazon_ads_budget_rules_snapshot` | `amazon_ads_structure_sync.py` | `account_id`, `snapshot_date`, `rule_id` | `snapshot_date` | snapshot; empty without budget rules |
| `amazon_ads_campaigns_snapshot` | `amazon_ads_structure_sync.py` | `account_id`, `snapshot_date`, `ad_product`, `campaign_id` | `snapshot_date` | snapshot |
| `amazon_ads_history_coverage` | `amazon_ads_history_sync.py` | `account_id`, `from_ms`, `to_ms`, `event_type`, `batch_key` | `from_ms` | coverage |
| `amazon_ads_history_events` | `amazon_ads_history_sync.py` | `account_id`, `timestamp_ms`, `entity_type`, `entity_id`, `change_type`, `previous_value`, `new_value` | `event_date` (profile time zone) | history; never delete |
| `amazon_ads_negatives_snapshot` | `amazon_ads_structure_sync.py` | `account_id`, `snapshot_date`, `ad_product`, `level`, `kind`, `negative_id` | `snapshot_date` | snapshot |
| `amazon_ads_portfolios_snapshot` | `amazon_ads_structure_sync.py` | `account_id`, `snapshot_date`, `portfolio_id` | `snapshot_date` | snapshot |
| `amazon_ads_targets_snapshot` | `amazon_ads_structure_sync.py` | `account_id`, `snapshot_date`, `ad_product`, `kind`, `target_id` | `snapshot_date` | snapshot |

## Amazon Marketing Cloud

Page: [amazon-marketing-cloud.md](amazon-marketing-cloud.md). Aggregates from AMC's clean room, one row set per query per window. Never sum shopper counts across windows.

| Table | Written by | Key | Time column | Kind |
|---|---|---|---|---|
| `amc_executions` | `amc_runner.py` | `execution_id` | `window_start` | coverage |
| `amc_ad_type_overlap` | `amc_runner.py` (`amc_queries/ad_type_overlap.sql`) | `window_start`, `window_end`, `saw_sp`, `saw_sb`, `saw_sd` (not enforced) | `window_start` |  |
| `amc_campaign_reach` | `amc_runner.py` (`amc_queries/campaign_reach.sql`) | `window_start`, `window_end`, `ad_product_type`, `campaign_id` (not enforced) | `window_start` |  |
| `amc_ntb_by_campaign` | `amc_runner.py` (`amc_queries/ntb_by_campaign.sql`) | `window_start`, `window_end`, `ad_product_type`, `campaign_id` (not enforced) | `window_start` |  |
| `amc_first_ad_to_purchase` | `amc_runner.py` (`amc_queries/first_ad_to_purchase.sql`) | `window_start`, `window_end`, `first_ad`, `first_class`, `lag_bucket`, `new_to_brand` (not enforced) | `window_start` |  |
| `amc_branded_search_exposure` | `amc_runner.py` (`amc_queries/branded_search_exposure.sql`) | `window_start`, `window_end`, `exposure` (not enforced) | `window_start` |  |
| `amc_time_to_conversion` | `amc_runner.py` (`amc_queries/time_to_conversion.sql`) | `window_start`, `window_end`, `ad_product_type`, `touch`, `lag_bucket` (not enforced) | `window_start` |  |
| `amc_frequency_conversion` | `amc_runner.py` (`amc_queries/frequency_conversion.sql`) | `window_start`, `window_end`, `impression_bucket` (not enforced) | `window_start` |  |
| `amc_ntb_by_search_term` | `amc_runner.py` (`amc_queries/ntb_by_search_term.sql`) | `window_start`, `window_end`, `customer_search_term` (not enforced) | `window_start` |  |
| `amc_asin_cross_sell` | `amc_runner.py` (`amc_queries/asin_cross_sell.sql`) | `window_start`, `window_end`, `advertised_asin`, `purchased_asin` (not enforced) | `window_start` |  |
| `amc_fsi_exposure_share` | `amc_runner.py` (`amc_queries/fsi_exposure_share.sql`) | `window_start`, `window_end`, `exposure_type`, `new_to_brand` (not enforced) | `window_start` |  |
| `amc_repeat_purchase_cohorts` | `amc_runner.py` (`amc_queries/repeat_purchase_cohorts.sql`) | `window_start`, `window_end`, `first_year`, `first_month`, `ad_exposed` (365-day window) (not enforced) | `window_start` |  |
| `amc_repurchase_interval` | `amc_runner.py` (`amc_queries/repurchase_interval.sql`) | `window_start`, `window_end`, `gap_bucket` (365-day window) (not enforced) | `window_start` |  |
| `amc_store_traffic_by_ingress` | `amc_runner.py` (`amc_queries/store_traffic_by_ingress.sql`) | `window_start`, `window_end`, `ingress_type`, `channel`, `device_type` (not enforced) | `window_start` |  |
| `amc_store_visitor_conversion` | `amc_runner.py` (`amc_queries/store_visitor_conversion.sql`) | `window_start`, `window_end`, `ingress_type` (not enforced) | `window_start` |  |
| `amc_store_page_performance` | `amc_runner.py` (`amc_queries/store_page_performance.sql`) | `window_start`, `window_end`, `store_name`, `page_id` (not enforced) | `window_start` |  |
| `amc_store_asin_engagement` | `amc_runner.py` (`amc_queries/store_asin_engagement.sql`) | `window_start`, `window_end`, `asin`, `event_type`, `event_sub_type`, `widget_type` (not enforced) | `window_start` |  |
| `amc_ntb_by_asin` | `amc_runner.py` (`amc_queries/ntb_by_asin.sql`) | `window_start`, `window_end`, `tracked_asin` (not enforced) | `window_start` |  |
| `amc_halo_by_campaign` | `amc_runner.py` (`amc_queries/halo_by_campaign.sql`) | `window_start`, `window_end`, `ad_product_type`, `campaign_id` (not enforced) | `window_start` |  |
| `amc_funnel_by_exposure` | `amc_runner.py` (`amc_queries/funnel_by_exposure.sql`) | `window_start`, `window_end`, `event_category`, `event_subtype`, `exposure_type` (not enforced) | `window_start` |  |
| `amc_first_touch_path` | `amc_runner.py` (`amc_queries/first_touch_path.sql`) | `window_start`, `window_end`, `first_touch`, `saw_sp`, `saw_sb`, `saw_sd` (not enforced) | `window_start` |  |
| `amc_ntb_customer_value` | `amc_runner.py` (`amc_queries/ntb_customer_value.sql`) | `window_start`, `window_end`, `acquired_year`, `acquired_month` (365-day window) (not enforced) | `window_start` |  |
| `amc_placement_performance` | `amc_runner.py` (`amc_queries/placement_performance.sql`) | `window_start`, `window_end`, `ad_product_type`, `placement_type` (not enforced) | `window_start` |  |
| `amc_placement_conversion` | `amc_runner.py` (`amc_queries/placement_conversion.sql`) | `window_start`, `window_end`, `ad_product_type`, `placement_type`, `traffic_event_subtype` (not enforced) | `window_start` |  |
| `amc_match_type_performance` | `amc_runner.py` (`amc_queries/match_type_performance.sql`) | `window_start`, `window_end`, `part`, `ad_product_type`, `match_type` (not enforced) | `window_start` |  |
| `amc_subscribe_and_save` | `amc_runner.py` (`amc_queries/subscribe_and_save.sql`) | `window_start`, `window_end`, `asin`, `exposure_type` (not enforced) | `window_start` |  |
| `amc_search_term_path` | `amc_runner.py` (`amc_queries/search_term_path.sql`) | `window_start`, `window_end`, `customer_search_term` (not enforced) | `window_start` |  |
| `amc_search_path_split` | `amc_runner.py` (`amc_queries/search_path_split.sql`) | `window_start`, `window_end`, `path`, `seen_lag`, `new_to_brand` (not enforced) | `window_start` |  |
| `amc_hour_of_day` | `amc_runner.py` (`amc_queries/hour_of_day.sql`) | `window_start`, `window_end`, `part`, `day_of_week`, `hour` (not enforced) | `window_start` |  |
| `amc_buyer_segments_inmarket` | `amc_runner.py` (`amc_queries/buyer_segments_inmarket.sql`) | `window_start`, `window_end`, `segment_id`, `segment_name` (not enforced) | `window_start` |  |
| `amc_buyer_segments_lifestyle` | `amc_runner.py` (`amc_queries/buyer_segments_lifestyle.sql`) | `window_start`, `window_end`, `segment_id`, `segment_name` (not enforced) | `window_start` |  |
| `amc_term_class_performance` | `amc_runner.py` (`amc_queries/term_class_performance.sql`) | `window_start`, `window_end`, `part`, `ad_product_type`, `term_class` (not enforced) | `window_start` | needs search_term_classes.json |
| `amc_term_class_by_placement` | `amc_runner.py` (`amc_queries/term_class_by_placement.sql`) | `window_start`, `window_end`, `part`, `ad_product_type`, `placement_type`, `match_type`, `term_class` (not enforced) | `window_start` | needs search_term_classes.json |
| `amc_competitor_term_performance` | `amc_runner.py` (`amc_queries/competitor_term_performance.sql`) | `window_start`, `window_end`, `part`, `ad_product_type`, `competitor_brand` (not enforced) | `window_start` | needs search_term_classes.json |
| `amc_competitor_term_products` | `amc_runner.py` (`amc_queries/competitor_term_products.sql`) | `window_start`, `window_end`, `competitor_brand`, `tracked_asin` (not enforced) | `window_start` | needs search_term_classes.json |

## Search-term classes

Page: [search-term-classes.md](search-term-classes.md). Brand / competitor / non-brand class for every search term in the warehouse, from your local rules file. No API calls.

| Table | Written by | Key | Time column | Kind |
|---|---|---|---|---|
| `search_term_classes` | `search_term_class_views.py` | `search_term` | — | `target_brand` / `target_kind` for ASIN terms |
| `amazon_ad_search_terms_classified` | `search_term_class_views.py` | — | `date` | view |
| `google_search_terms_classified` | `search_term_class_views.py` | — | `date` | view |
| `search_term_class_daily` | `search_term_class_views.py` | — | `date` | view |
| `amc_ntb_by_search_term_classified` | `search_term_class_views.py` | — | `window_start` | view |
| `amc_search_term_path_classified` | `search_term_class_views.py` | — | `window_start` | view |

## Amazon Brand Analytics

Page: [amazon-brand-analytics.md](amazon-brand-analytics.md). Market-wide search behaviour: search query performance, market basket, repeat purchase, monthly search terms.

| Table | Written by | Key | Time column | Kind |
|---|---|---|---|---|
| `amazon_asin_category` | `amazon_search_terms_monthly.py` | `asin` | — |  |
| `amazon_ba_market_basket` | `amazon_ba_sync.py` | `week_start`, `asin`, `purchased_with_asin` | `week_start` |  |
| `amazon_ba_repeat_purchase` | `amazon_ba_sync.py` | `period_start`, `period_type`, `asin` | `period_start` |  |
| `amazon_ba_search_catalog` | `amazon_ba_sync.py` | `week_start`, `asin` | `week_start` |  |
| `amazon_ba_search_terms` | `amazon_ba_sync.py` | `week_start`, `department`, `search_term`, `click_share_rank` | `week_start` |  |
| `amazon_search_term_coverage` | `amazon_search_terms_monthly.py` | `month` | `month` | coverage |
| `amazon_search_term_monthly` | `amazon_search_terms_monthly.py` | `month`, `category`, `search_term` | `month` |  |
| `amazon_sqp` | `amazon_sqp_sync.py` | `week_start`, `asin`, `search_query` | `week_start` |  |
| `amazon_sqp_coverage` | `amazon_sqp_sync.py` | `week_start`, `asin` | `week_start` | coverage |

## Amazon Vendor Central (1P)

Page: [amazon-vendor.md](amazon-vendor.md). Amazon's retail sales of stock it bought from you, the purchase orders behind them, and what Amazon paid you net of deductions (`amazon_vendor_remittance*`: sum `amount_paid`, never `total_amount`, across payments), Amazon's demand forecast (one generation per snapshot: never sum across `forecast_generation_date`), and Data Kiosk weekly analytics (use `amazon_vendor_kiosk_weekly_total` for account numbers: the ASIN rows cover only part of the units). **Never add these to `orders`, Shopify or seller numbers**, and never sum sales or inventory rows across `distributor_view` / `selling_program`: they are different measurements of overlapping sales. `*_total` tables are the report's own account-level aggregate, one row per day.

| Table | Written by | Key | Time column | Kind |
|---|---|---|---|---|
| `amazon_vendor_coverage` | `amazon_vendor_sync.py` | `report`, `options_key`, `date` | `date` | coverage |
| `amazon_vendor_inventory_daily` | `amazon_vendor_sync.py` | `date`, `asin`, `distributor_view`, `selling_program` | `date` |  |
| `amazon_vendor_inventory_daily_total` | `amazon_vendor_sync.py` | `date`, `distributor_view`, `selling_program` | `date` |  |
| `amazon_vendor_net_ppm_daily` | `amazon_vendor_sync.py` | `date`, `asin` | `date` |  |
| `amazon_vendor_net_ppm_daily_total` | `amazon_vendor_sync.py` | `date` | `date` |  |
| `amazon_vendor_po` | `amazon_vendor_po_sync.py` | `purchase_order_number` | `purchase_order_date` |  |
| `amazon_vendor_po_coverage` | `amazon_vendor_po_sync.py` | `endpoint`, `filter_kind`, `window_start`, `window_end` | `window_start` | coverage |
| `amazon_vendor_po_item_status` | `amazon_vendor_po_sync.py` | `purchase_order_number`, `item_sequence_number` | `po_last_updated` |  |
| `amazon_vendor_po_items` | `amazon_vendor_po_sync.py` | `purchase_order_number`, `item_sequence_number` | — |  |
| `amazon_vendor_catalog` | `amazon_vendor_kiosk_sync.py` | `asin` | `last_seen_week` | snapshot |
| `amazon_vendor_forecast` | `amazon_vendor_forecast_sync.py` | `forecast_generation_date`, `selling_program`, `asin`, `week_start` | `forecast_generation_date` (as of), `week_start` (forecast week) | snapshot |
| `amazon_vendor_kiosk_coverage` | `amazon_vendor_kiosk_sync.py` | `week_start` | `week_start` | coverage |
| `amazon_vendor_kiosk_weekly` | `amazon_vendor_kiosk_sync.py` | `week_start`, `asin` | `week_start` |  |
| `amazon_vendor_kiosk_weekly_total` | `amazon_vendor_kiosk_sync.py` | `week_start` | `week_start` |  |
| `amazon_vendor_remittance` | `amazon_vendor_remittance_sync.py` | `unique_payment_id` | `payment_date` |  |
| `amazon_vendor_remittance_coverage` | `amazon_vendor_remittance_sync.py` | `window_start`, `window_end` | `window_start` | coverage |
| `amazon_vendor_remittance_lines` | `amazon_vendor_remittance_sync.py` | `unique_payment_id`, `line_no` | `invoice_issue_date` (payment date via the header) |  |
| `amazon_vendor_sales_daily` | `amazon_vendor_sync.py` | `date`, `asin`, `distributor_view`, `selling_program` | `date` |  |
| `amazon_vendor_sales_daily_total` | `amazon_vendor_sync.py` | `date`, `distributor_view`, `selling_program` | `date` |  |
| `amazon_vendor_traffic_daily` | `amazon_vendor_sync.py` | `date`, `asin` | `date` |  |
| `amazon_vendor_traffic_daily_total` | `amazon_vendor_sync.py` | `date` | `date` |  |

## Amazon Seller (SP-API)

Page: [amazon-seller.md](amazon-seller.md). Inventory (FBA and AWD), returns, sales rank, fees, economics, traffic, event pulls, Voice of the Customer, listing quality. Retail orders themselves live in `orders`.

| Table | Written by | Key | Time column | Kind |
|---|---|---|---|---|
| `amazon_awd_inventory` | `amazon_awd_sync.py` | `snapshot_date`, `sku` | `snapshot_date` | snapshot |
| `amazon_economics` | `amazon_economics_sync.py` | `week_start`, `asin` | `week_start` |  |
| `amazon_event_asin` | `amazon_event_pull.py` | `event_id`, `asin` | `range_start` |  |
| `amazon_event_pull` | `amazon_event_pull.py` | `event_id` | `range_start` |  |
| `amazon_fba_promotions` | `amazon_fees_sync.py` | `shipment_item_id`, `item_promotion_id` | `shipment_date` |  |
| `amazon_fba_reimbursements` | `amazon_fees_sync.py` | `reimbursement_id`, `sku`, `amazon_order_id` | `approval_date` |  |
| `amazon_fba_storage_fees` | `amazon_fees_sync.py` | `month_of_charge`, `fnsku`, `fulfillment_center` | `month_of_charge` |  |
| `amazon_fee_preview` | `amazon_fees_sync.py` | `snapshot_date`, `sku` | `snapshot_date` | snapshot |
| `amazon_fees_coverage` | `amazon_fees_sync.py` | `report`, `week_start` | `week_start` | coverage |
| `amazon_fulfilled_shipments` | `amazon_fees_sync.py` | `shipment_item_id` | `shipment_date` |  |
| `amazon_inventory` | `amazon_inventory_sync.py` | `snapshot_date`, `sku` | `snapshot_date` | snapshot |
| `amazon_listing_quality` | `amazon_listing_quality_sync.py` | `seller_sku` | — |  |
| `amazon_listing_quality_issues` | `amazon_listing_quality_sync.py` | `seller_sku`, `issue_seq` | — |  |
| `amazon_returns` | `amazon_returns_sync.py` | `order_id`, `sku`, `return_date`, `license_plate_number` | `return_date` |  |
| `amazon_sales_rank` | `amazon_rank_sync.py` | `snapshot_date`, `asin` | `snapshot_date` | snapshot |
| `amazon_traffic_coverage` | `amazon_traffic_sync.py` | `period_kind`, `period_key` | `range_start` | coverage |
| `amazon_traffic_daily` | `amazon_traffic_sync.py` | `date` | `date` |  |
| `amazon_traffic_monthly` | `amazon_traffic_sync.py` | `month`, `asin` | `month` |  |
| `amazon_traffic_monthly_account` | `amazon_traffic_sync.py` | `month` | `month` |  |
| `amazon_traffic_weekly` | `amazon_traffic_sync.py` | `week_start`, `asin` | `week_start` |  |
| `amazon_voc` | `voc_import.py` | `snapshot_date`, `sku` | `snapshot_date` | snapshot |
| `dim_event_calendar` | `amazon_event_pull.py` | `event_id` | — |  |

## Shopify (customers)

Page: [shopify.md](shopify.md). The customer dimension: tags, consent, metafields, flag history. No email, name, phone or address is stored by design. Order-level Shopify tables are under Core.

| Table | Written by | Key | Time column | Kind |
|---|---|---|---|---|
| `shopify_customer_flag_history` | `shopify_customers_sync.py` | `customer_id`, `observed_date` | `observed_date` | snapshot |
| `shopify_customer_metafields` | `shopify_customers_sync.py` | `customer_id`, `namespace`, `key` | `updated_at` |  |
| `shopify_customers` | `shopify_customers_sync.py` | `customer_id` | `created_at` |  |

## TikTok Shop

Page: [tiktok-shop.md](tiktok-shop.md). Videos and LIVE sessions (with tagged products), creators and the Marketplace, affiliate order lines and sample applications, settlements and fees, listing quality, Fulfilled by TikTok inventory.

| Table | Written by | Key | Time column | Kind |
|---|---|---|---|---|
| `tiktok_affiliate_order_coverage` | `tiktok_affiliate_sync.py` | `window_start`, `window_end` | `window_start` | coverage |
| `tiktok_affiliate_order_lines` | `tiktok_affiliate_sync.py` | `order_id`, `line_no` | `order_date` |  |
| `tiktok_affiliate_sample_applications` | `tiktok_affiliate_sync.py` | `application_id` | `first_seen_at` |  |
| `tiktok_affiliate_sample_coverage` | `tiktok_affiliate_sync.py` | `kind`, `key` | — | coverage |
| `tiktok_category_top` | `tiktok_creator_marketplace_sync.py` | `category_id` | — |  |
| `tiktok_creator_handle_history` | `tiktok_affiliate_sync.py` | `creator_open_id`, `username` | `first_seen_at` |  |
| `tiktok_creator_marketplace` | `tiktok_creator_marketplace_sync.py` | `creator_handle` | — |  |
| `tiktok_creator_xwalk` | `tiktok_affiliate_sync.py` | `creator_open_id` | — |  |
| `tiktok_creators` | `tiktok_creators_sync.py` | `handle`, `source_file` | — |  |
| `tiktok_fbt_goods` | `tiktok_fbt_sync.py` | `goods_id` | — |  |
| `tiktok_fbt_inventory` | `tiktok_fbt_sync.py` | `snapshot_date`, `fbt_warehouse_id`, `goods_id` | `snapshot_date` | snapshot |
| `tiktok_fbt_inventory_records` | `tiktok_fbt_sync.py` | `goods_id`, `fbt_warehouse_id`, `create_time`, `order_id`, `goods_type`, `initial_on_hand`, `final_on_hand` | `record_date` |  |
| `tiktok_fbt_snapshot_log` | `tiktok_fbt_sync.py` | `snapshot_date` | `snapshot_date` | log |
| `tiktok_listing_quality` | `tiktok_listing_quality_sync.py` | `product_id` | — |  |
| `tiktok_listing_quality_issues` | `tiktok_listing_quality_sync.py` | `product_id`, `field`, `code` | — |  |
| `tiktok_sample_order_creator` | `tiktok_affiliate_sync.py` | `order_id`, `application_id` | `order_date` |  |
| `tiktok_settlement_components` | `tiktok_finance_sync.py` | `statement_id`, `field` | — |  |
| `tiktok_settlement_orders` | `tiktok_finance_sync.py` | `statement_id`, `order_id` | `order_create_time` |  |
| `tiktok_settlements` | `tiktok_finance_sync.py` | `id` | `statement_time` |  |
| `tiktok_shop_live_products` | `tiktok_live_sync.py` | `product_id`, `date` | `date` |  |
| `tiktok_shop_lives` | `tiktok_live_sync.py` | `live_id`, `account_type`, `window_start`, `window_end` | `window_start` |  |
| `tiktok_shop_performance` | `tiktok_analytics_sync.py` | `date`, `content_type` | `date` |  |
| `tiktok_shop_video_products` | `tiktok_videos_sync.py` | `video_id`, `account_type`, `product_id` | `first_seen` |  |
| `tiktok_shop_video_products_coverage` | `tiktok_videos_sync.py` | `account_type`, `window_start`, `window_end` | `window_start` | coverage |
| `tiktok_shop_videos` | `tiktok_videos_sync.py` | `video_id`, `account_type`, `window_start`, `window_end` | `window_start` |  |
| `tiktok_weekly_product` | `tiktok_finance_sync.py` | — | — | view |

## Klaviyo

Page: [klaviyo.md](klaviyo.md). Email campaign and flow performance, audience growth, daily attributed revenue.

| Table | Written by | Key | Time column | Kind |
|---|---|---|---|---|
| `klaviyo_attributed_daily` | `klaviyo_sync.py` | `date`, `dimension_type`, `dimension_id` | `date` |  |
| `klaviyo_audience_growth` | `klaviyo_sync.py` | `audience_id`, `month_start` | `month_start` |  |
| `klaviyo_campaigns` | `klaviyo_sync.py` | `campaign_id` | `send_time` |  |
| `klaviyo_flows` | `klaviyo_sync.py` | `flow_id`, `channel`, `month_start` | `month_start` |  |

## Postscript (SMS)

Page: [postscript.md](postscript.md). SMS subscriber counts and keyword trigger snapshots. No SMS revenue is available from this API.

| Table | Written by | Key | Time column | Kind |
|---|---|---|---|---|
| `postscript_keywords_daily` | `postscript_sync.py` | `date`, `keyword_id` | `date` |  |
| `postscript_subscriber_daily` | `postscript_sync.py` | `date` | `date` |  |
| `postscript_subscribers` | `postscript_sync.py` | `ps_id` | `created_at` |  |

## Flexport

Page: [flexport.md](flexport.md). 3PL catalog and inventory, realized outbound shipping cost per order, returns, inbounds.

| Table | Written by | Key | Time column | Kind |
|---|---|---|---|---|
| `flexport_catalog_sync_state` | `flexport_sync.py` | `key` | — | state |
| `flexport_inbound_lines` | `flexport_inbounds_sync.py` | `inbound_id`, `shipment_item_id` | — |  |
| `flexport_inbounds` | `flexport_inbounds_sync.py` | `id` | `arrived_at` |  |
| `flexport_inventory` | `flexport_sync.py` | `snapshot_date`, `logistics_sku` | `snapshot_date` | snapshot |
| `flexport_order_costs` | `flexport_orders_sync.py` | `order_id` | `created_at` |  |
| `flexport_order_packages` | `flexport_orders_sync.py` | `order_id`, `package_id` | — |  |
| `flexport_order_sync_state` | `flexport_orders_sync.py` | `key` | `updated_at` | state |
| `flexport_products` | `flexport_sync.py` | `logistics_sku` | `created_at` |  |
| `flexport_return_lines` | `flexport_returns_sync.py` | `return_id`, `line_no` | — |  |
| `flexport_returns` | `flexport_returns_sync.py` | `id` | `shipped_at` |  |
| `flexport_returns_walks` | `flexport_returns_sync.py` | `run_id` | — | log |

## Purple Dot

Page: [purple-dot.md](purple-dot.md). Pre-order and waitlist bookings, waitlist inventory.

| Table | Written by | Key | Time column | Kind |
|---|---|---|---|---|
| `purple_dot_preorder_exports` | `purple_dot_sync.py` | `preorder_id`, `shopify_order_id` | — |  |
| `purple_dot_preorder_lines` | `purple_dot_sync.py` | `preorder_id`, `line_id` | — |  |
| `purple_dot_preorders` | `purple_dot_sync.py` | `id` | `created_at` |  |
| `purple_dot_sync_state` | `purple_dot_sync.py` | `key` | `updated_at` | state |
| `purple_dot_waitlist_inventory` | `purple_dot_sync.py` | `snapshot_date`, `waitlist_id`, `variant_id` | `snapshot_date` | snapshot |
| `purple_dot_waitlists` | `purple_dot_sync.py` | `id` | `created_at` |  |

## Reacher (TikTok Shop affiliate platform)

Page: [reacher.md](reacher.md). Creator, sample-request and GMV Max ad-spend history, affiliate funnel metrics.

| Table | Written by | Key | Time column | Kind |
|---|---|---|---|---|
| `reacher_automation` | `reacher_sync.py` | `automation_id` | `created_at` |  |
| `reacher_automation_product` | `reacher_sync.py` | `automation_id`, `product_id` | `created_at` |  |
| `reacher_creator` | `reacher_sync.py` | `creator_handle` | `created_at` |  |
| `reacher_creator_product_weekly` | `reacher_sync.py` | `week_start`, `creator_handle`, `product_id` | `week_start` |  |
| `reacher_creator_video_weekly` | `reacher_sync.py` | `week_start`, `creator_handle` | `week_start` |  |
| `reacher_creator_weekly` | `reacher_sync.py` | `week_start`, `creator_handle` | `week_start` |  |
| `reacher_gmv_max_campaign` | `reacher_sync.py` | `campaign_id` | — |  |
| `reacher_gmv_max_daily` | `reacher_sync.py` | `campaign_id`, `date` | `date` |  |
| `reacher_gmv_max_product_daily` | `reacher_sync.py` | `date`, `campaign_id`, `product_id` | `date` |  |
| `reacher_metrics_daily` | `reacher_sync.py` | `date`, `metric` | `date` |  |
| `reacher_outreach_weekly` | `reacher_sync.py` | `week_start` | `week_start` |  |
| `reacher_product_weekly` | `reacher_sync.py` | `week_start`, `product_id` | `week_start` |  |
| `reacher_sample_product_weekly` | `reacher_sync.py` | `week_start`, `product_id` | `week_start` |  |
| `reacher_sample_request` | `reacher_sync.py` | `creator_handle`, `product_id` | `updated_at` |  |
| `reacher_sample_request_weekly` | `reacher_sync.py` | `week_start`, `creator_handle`, `product_id` | `week_start` |  |
| `reacher_shop_gmv_daily` | `reacher_sync.py` | `date` | `date` |  |
| `reacher_shop_health_daily` | `reacher_sync.py` | `date` | `date` |  |
| `reacher_sync_state` | `reacher_sync.py` | `key` | `updated_at` | state |
| `reacher_video_creative` | `reacher_sync.py` | `week_start`, `video_id` | `week_start` |  |

## Catalog and cross-channel identity

Page: [catalog.md](catalog.md). Shopify, TikTok Shop and Amazon catalogs, the Shopify price change-log, and `product_xref`, which translates product ids between channels (read by the `product_lookup` tool).

| Table | Written by | Key | Time column | Kind |
|---|---|---|---|---|
| `catalog_amazon` | `catalog_sync.py` | `seller_sku` | — |  |
| `catalog_shopify` | `catalog_sync.py` | `variant_id` | — |  |
| `catalog_shopify_market_price` | `catalog_sync.py` | `variant_id`, `country` | — |  |
| `catalog_tiktok` | `catalog_sync.py` | `product_id`, `sku_id` | — |  |
| `product_xref` | `catalog_sync.py` | `channel`, `channel_id`, `channel_sku` | — |  |
| `shopify_price_history` | `catalog_sync.py` | `variant_id`, `observed_date` | `observed_date` | snapshot |

## Algolia (on-site search and browse)

Page: [algolia.md](algolia.md). Collection-grid placement snapshots and search/browse engagement.

| Table | Written by | Key | Time column | Kind |
|---|---|---|---|---|
| `algolia_click_positions` | `algolia_sync.py` | `date`, `position_from` | `date` |  |
| `algolia_daily` | `algolia_sync.py` | `date` | `date` |  |
| `algolia_product_engagement` | `algolia_sync.py` | `date`, `object_id` | `date` |  |
| `algolia_searches` | `algolia_sync.py` | `date`, `query` | `date` |  |
| `collection_placement` | `algolia_sync.py` | `snapshot_date`, `collection`, `position` | `snapshot_date` | snapshot |

## Factory production tracking

Page: [factory-production.md](factory-production.md). Vendor production spreadsheets, header-matched into one table.

| Table | Written by | Key | Time column | Kind |
|---|---|---|---|---|
| `factory_production_status` | `factory_status_import.py` | `snapshot_date`, `source_file`, `source_sheet`, `row_num` | `snapshot_date` | snapshot |

## Operations and health

Page: [health.md](health.md). Alert state for `health_alerts.py`.

| Table | Written by | Key | Time column | Kind |
|---|---|---|---|---|
| `health_state` | `health_alerts.py` | `check_name` | `first_seen` | state |

## Not in the database

These look like tables but are not. Do not query them.

- **Sheets and Apps Script** (`docs/google-sheets.md`) are opt-in MCP *write* tools that touch Google Sheets, never the warehouse.
- **Feed and promotion exports** (`merchant_center_labels_export.py`, `gmc_promotions_sync.py`, `meta_catalog_labels_sync.py`) are write-capable scripts that push to Google Sheets, Merchant Center promotions or a Meta catalog, and are dry runs unless given `--execute`. They create no tables here; their runs are logged in `sync_log`.
- **BigQuery mirror** (`bq_mirror_sync.py`) copies warehouse tables out to BigQuery ([operations.md](operations.md)). The SQLite file stays the source of truth.

