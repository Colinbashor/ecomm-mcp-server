# Google Ads

Campaign-level spend/clicks/conversions (core), plus three standalone scripts
for everything the campaign-level connector can't reach: search terms,
keyword-level performance, Shopping/Performance Max product demand, and
current-state campaign/asset/conversion-action configuration.

## Scripts

| Script | Type | Covers |
|---|---|---|
| `warehouse/connectors/google_ads.py` | core, via `run_sync.py --only google` | daily campaign spend/clicks/impressions/conversions/revenue into `ad_metrics` |
| `google_ads_detail_sync.py` | standalone | search terms, keywords + Quality Score, paid-vs-organic overlap, conversion-action attribution, device split, Shopping/PMax product demand, PMax search themes |
| `google_ads_structure_sync.py` | standalone | current-state snapshots: campaigns, asset groups + assets, listing-group filters, conversion-action setup |
| `google_ads_mutate.py` | standalone, **write-capable** | pause or remove a campaign, remove an ad group, change bidding strategy, a TARGET_ROAS campaign's target, or TIS bid ceiling, demote a conversion action to secondary, append a `final_url_suffix` (UTMs) to campaigns, restrict a Shopping campaign to one feed label, edit a Performance Max *or* standard Shopping listing-group filter tree, add/remove keywords, add/remove/flip `user_list` audience criteria on a campaign, edit an Audience's segment membership, end a Campaign Experiment, build a new search campaign from scratch (budget → campaign → ad group → keywords), clone a Performance Max campaign into a new paused one scoped to one custom-label segment, copy an RSA between ad groups, set campaign geo/language targeting, manage campaign-level negative keywords and shared negative-keyword/brand-exclusion sets, enable a campaign, set per-keyword final URLs, update a shared budget |
| `google_ads_audit.py` | standalone, **read-only** | audit report: tracking templates and auto-tagging, which conversion actions count, reconciliation with GA4 and Shopify, budget/rank-limited campaigns, ad and product disapprovals, brand vs non-brand, trends, user access. Skill: `.claude/skills/google-ads-audit` |
| `google_ads_pmax_images.py` | standalone, **write-capable** | list Performance Max asset groups with their image counts; upload local JPEG/PNG files as image assets and link them to an asset group (field chosen by aspect ratio, 20-image cap enforced); unlink images from a group. Built on `google_ads_mutate.py`'s client helpers |

The structure connector in particular is aimed at "this campaign looks funded
but isn't serving" — a question spend/impression metrics alone usually can't
answer.

`google_ads_mutate.py` is the one script in this repo that changes anything
in your live Google Ads account (`meta_ads_mutate.py` is its Meta sibling — see
[meta-ads.md](meta-ads.md)). Every subcommand except `end-experiment` sends
`validate_only=True` (full server-side validation, zero changes committed)
unless you pass `--execute`. `end-experiment` has no validate mode: without
`--execute` it only prints what it would do and makes no API call. See the
module docstring before using the script.

## Setup

1. Create an OAuth **Desktop app** client in Google Cloud.
2. Put `GOOGLE_ADS_CLIENT_ID` and `GOOGLE_ADS_CLIENT_SECRET` in `.env`. The
   auth helper exits immediately if either is missing.
3. Run the interactive auth helper. It opens a browser, requests the single
   `https://www.googleapis.com/auth/adwords` scope, and writes
   `GOOGLE_ADS_REFRESH_TOKEN` into `.env` for you. It writes only that one
   variable.

   ```bash
   python google_auth.py
   ```
4. Fill in the rest of the `Google Ads` block in `.env`:

   | Variable | Notes |
   |---|---|
   | `GOOGLE_ADS_DEVELOPER_TOKEN` | from the API Center of your Ads manager account |
   | `GOOGLE_ADS_CLIENT_ID` / `GOOGLE_ADS_CLIENT_SECRET` | from the OAuth client above |
   | `GOOGLE_ADS_REFRESH_TOKEN` | written by `google_auth.py` |
   | `GOOGLE_ADS_LOGIN_CUSTOMER_ID` | the manager (MCC) account, digits only |
   | `GOOGLE_ADS_CUSTOMER_ID` | the ad account to pull, digits only |

`google_ads_detail_sync.py` and `google_ads_structure_sync.py` reuse these
same variables — nothing new to configure.

## Usage

```bash
python run_sync.py --only google         # core campaign metrics, start = today − 7 through today (inclusive)
python google_ads_detail_sync.py          # search terms, keywords, product demand; start = today − 3 (--days 3)
                                          # (lagging grains reach further back: google_paid_organic ≥ 10 days,
                                          #  google_conversion_actions_daily ≥ 35 days — see Notes)
python google_ads_detail_sync.py --days 30
python google_ads_detail_sync.py --start 2026-01-01 --end 2026-01-31
python google_ads_detail_sync.py --only google_pmax_search_themes --start 2026-01-01 --end 2026-01-31
python google_ads_structure_sync.py       # current-state config snapshot, as of today
python google_ads_structure_sync.py --date 2026-01-15   # or --only campaigns,asset_groups

# google_ads_mutate.py — every subcommand below except end-experiment defaults to
# validate_only=True (server-side validation, zero changes committed); add --execute
# to apply it. end-experiment without --execute makes no API call at all.
python google_ads_mutate.py pause-campaign --campaign-id 10000000001
python google_ads_mutate.py pause-campaign --campaign-id 10000000001 --execute
python google_ads_mutate.py remove-campaigns --campaign-id 10000000001 --campaign-id 10000000002 --execute
python google_ads_mutate.py end-experiment --experiment-id 2000000002 --execute
python google_ads_mutate.py set-bidding --campaign-id 10000000002 --target-roas 2.5
python google_ads_mutate.py set-bidding --campaign-id 10000000002 --maximize-conversion-value --execute
python google_ads_mutate.py replace-filter --campaign-id 10000000002 \
    --asset-group-id 2000000002 --remove-filter-id 30000000002 \
    --dimension custom_label_0 --value "Winter - Proven Seller" --parent-id 30000000003 --execute
python google_ads_mutate.py build-tier-subdivision --campaign-id 10000000003 \
    --asset-group-id 2000000001 --remove-filter-id 30000000001 \
    --dimension custom_label_0 --include "A - Hero" --include "B - Scale up" --execute
python google_ads_mutate.py build-tier-subdivision --campaign-id 10000000003 \
    --asset-group-id 2000000001 --remove-filter-id 30000000001 \
    --parent-id 12163354800 --parent-dimension custom_label_0 --parent-case-value "A - Hero" \
    --dimension custom_label_2 --include "Clearance" --execute   # nest instead of root

python google_ads_mutate.py set-tis-ceiling --campaign-id 10000000002 --ceiling 1.25 --execute
python google_ads_mutate.py set-shopping-feed-label --campaign-id 10000000002 --feed-label US --execute

python google_ads_mutate.py add-keywords --ad-group-id 100000000004 --file keywords.txt --execute
python google_ads_mutate.py remove-ad-group-criterion --ad-group-id 100000000004 --criterion-id 987654 --execute
python google_ads_mutate.py remove-ad-group --ad-group-id 100000000004 --execute

# user_list (RLSA) audience criteria on a campaign
python google_ads_mutate.py add-campaign-negative-user-list --campaign-id 10000000002 \
    --user-list-id 1234567890 --execute
python google_ads_mutate.py flip-campaign-user-list-to-negative --campaign-id 10000000002 \
    --old-criterion-id 555 --user-list-id 1234567890 --execute

# an Audience resource's own segment membership (distinct from campaign criteria above)
python google_ads_mutate.py add-audience-user-lists --audience-id 111222333 \
    --user-list-id 1234567890 --execute
python google_ads_mutate.py remove-audience-segment --audience-id 111222333 \
    --user-list-id 1234567890 --execute

# standard Shopping's counterpart to build-tier-subdivision (different object/service/enum — see Notes)
python google_ads_mutate.py build-shopping-tier-subdivision --ad-group-id 100000000004 \
    --parent-id 987650 --remove-criterion-id 987651 \
    --parent-dimension product_brand --parent-case-value "" \
    --dimension custom_label_0 --include "A - Hero" --include "B - Scale up" --execute
python google_ads_mutate.py add-pmax-tier-include --asset-group-id 2000000001 \
    --parent-id 30000000001 --dimension custom_label_0 --value "C - Maintain" --execute
python google_ads_mutate.py add-shopping-tier-include --ad-group-id 100000000004 \
    --parent-id 987651 --dimension custom_label_0 --value "C - Maintain" --execute

# stand up a new Search campaign from scratch — each step validates against
# REAL prior state rather than building one atomic multi-resource request
python google_ads_mutate.py create-budget --name "Brand — US" --daily-amount 50 --execute
python google_ads_mutate.py create-search-campaign --name "Brand — US" --budget-id 22334455 \
    --target-roas 4.0 --execute
python google_ads_mutate.py create-ad-group --name "Brand terms" --campaign-id 10000000002 --execute
python google_ads_mutate.py set-campaign-geo --campaign-id 10000000002 \
    --geo-target-constant 2840 --execute            # 2840 = United States
python google_ads_mutate.py set-campaign-language --campaign-id 10000000002 \
    --language-constant 1000 --execute               # 1000 = English
python google_ads_mutate.py add-keywords --ad-group-id 100000000004 --file keywords.txt \
    --match-type EXACT --execute
python google_ads_mutate.py enable-campaign --campaign-id 10000000002 --execute   # the deliberate go-live step

# clone a PMax campaign into a new PAUSED one that serves only one custom-label
# segment, with its own budget + tROAS — ONE atomic mutate (see the prose below)
python google_ads_mutate.py create-pmax-campaign --name "PMax - Fast Sellers" --source-campaign-id 1234567890 --daily-budget 500 --target-roas 4.0 --dimension custom_label_4 --include "Fast"
python google_ads_mutate.py create-pmax-campaign --name "PMax - Fast Sellers" --source-campaign-id 1234567890 --source-asset-group-id 9876543210 --daily-budget 500 --target-roas 4.0 --dimension custom_label_4 --include "Fast" --include "Steady" --execute

# copy an existing ENABLED responsive search ad into a new ad group
python google_ads_mutate.py copy-rsa --source-ad-group-id 100000000004 \
    --target-ad-group-id 118472772999 --execute

# campaign-level negative keywords + shared negative sets
python google_ads_mutate.py add-campaign-negative-keywords --campaign-id 10000000002 \
    --file negatives.txt --match-type EXACT --execute
python google_ads_mutate.py add-campaign-negative-brand-list --campaign-id 10000000002 \
    --shared-set-id 998877 --execute
python google_ads_mutate.py attach-shared-set --campaign-id 10000000002 \
    --shared-set-id 998877 --execute

# per-keyword landing pages from a TSV of `keyword<TAB>final_url`
python google_ads_mutate.py set-keyword-urls --ad-group-id 100000000004 --file urls.tsv --execute

# raise or lower a (possibly shared) budget's daily amount
python google_ads_mutate.py update-budget --budget-id 22334455 --daily-amount 75 --execute

# update the target on a campaign that runs genuine TARGET_ROAS (NOT set-bidding — see the prose below)
python google_ads_mutate.py update-target-roas --campaign-id 10000000002 --target-roas 3.5 --execute

# demote a duplicate/double-counting conversion action to secondary
python google_ads_mutate.py set-conversion-action-secondary --conversion-action-id 123456789 --execute

# append UTMs to several campaigns' landing URLs in ONE atomic request
python google_ads_mutate.py set-final-url-suffix --campaign-id 10000000002 --campaign-id 10000000003 \
    --suffix "utm_source=google&utm_medium=cpc&utm_campaign={campaignid}" --execute

# documented dead end — Google rejects an empty template (TOO_SHORT); see the prose below
python google_ads_mutate.py clear-campaign-tracking-template --campaign-id 10000000002
```

`remove-campaigns` accepts repeated `--campaign-id` to remove several in one
mutate request. Always run a subcommand without `--execute` first, read the
validation result, then re-run with `--execute` once it validates clean.

`create-search-campaign` always creates the campaign **paused** — un-pausing
(`enable-campaign`) is a deliberate, separate step once ad copy and review are
done. It also creates no ad: a Search campaign can't serve without one, and
requiring a human to add ad copy (via the UI, or `copy-rsa` from an existing
ad group) is both a safety interlock and honest about who owns ad content.
`create-search-campaign` sets **no** geo or language targeting.
Both `create-search-campaign` and `create-pmax-campaign` hardcode
`contains_eu_political_advertising = DOES_NOT_CONTAIN_EU_POLITICAL_ADVERTISING`
(the field is required on create since API v24). If your account does run EU
political ads, change that line in `google_ads_mutate.py` before you use either
command.
`set-campaign-geo`/`set-campaign-language` exist because an unset geo or
language target means "target literally everywhere / every language," not
"inherit a sensible default." Run both before `enable-campaign`.
`create-pmax-campaign` is the Performance Max counterpart, built the
opposite way: PMax will not accept a campaign without its budget and asset
group in the same request, so every resource goes into ONE
`GoogleAdsService.mutate` with temporary ids, and the validate-only dry run
checks the whole build atomically. It clones a running PMax campaign (Merchant
Center link and feed label, URL suffix / tracking template, asset automation
settings, brand-guidelines assets, LOCATION / LANGUAGE / BRAND_LIST criteria,
enabled negative-keyword shared sets, and one asset group's URLs, asset links
and audience / search-theme signals) and changes only the name, the
non-shared daily budget, the tROAS (`maximize_conversion_value.target_roas`)
and the listing tree, which becomes a SUBDIVISION on `--dimension` with one
`UNIT_INCLUDED` leaf per `--include` value and an index-only `UNIT_EXCLUDED`
"everything else" leaf. Asset links are re-linked by id, not copied, and only
`ADVERTISER`-source links are taken: Google rejects automatically created
assets on create and regenerates its own. The source must have exactly one
enabled asset group, or you pass `--source-asset-group-id`. The new campaign
is always created **paused**; use `enable-campaign` to go live. Inside it, the
new asset group takes the campaign's `--name` and is created `ENABLED`, so it
serves as soon as the campaign does. Brand-guidelines assets are cloned only
when the source campaign has brand guidelines turned on. `--target-roas` is a
ratio (`4.0` = 400%), and `--dimension` accepts `custom_label_0` to
`custom_label_4`. A common use
is splitting a segment your feed already labels (sell-through pace, margin
tier, season) into its own campaign so it can get a different budget and
return target from the rest of the catalog.
`copy-rsa` copies the first `ENABLED` responsive search ad it finds in the
source ad group (one ad only), and the copy is created `ENABLED`. It won't
serve until the campaign itself is enabled. `add-keywords`' `--match-type` defaults to `BROAD`
(preserving its original hardcoded behavior); `add-campaign-negative-keywords`
defaults to `EXACT` instead, deliberately, since a negative keyword
defaulting to broad match would exclude a much wider set of queries than
likely intended.

`update-budget` prints the budget's current and new daily amount,
`explicitly_shared`, and `reference_count` before mutating. It also prints a
`!! SHARED BUDGET` warning when more than one campaign uses the budget,
since a change affects every campaign on it, not just the one you had in
mind. It does **not** list those campaigns by name, so query `campaign`
with `campaign.campaign_budget` if you need to know which ones they are.

Both Shopping tier commands (`build-shopping-tier-subdivision`,
`add-shopping-tier-include`) set `cpc_bid_micros` on every `UNIT` leaf they
create, via `--cpc-bid-micros` (default `10000` = $0.01). Standard Shopping
requires a bid on each leaf even under automated bidding such as tROAS,
which ignores it.

Several flags can be repeated: `--campaign-id` on `remove-campaigns`, `set-final-url-suffix` and `clear-campaign-tracking-template`,
`--user-list-id` on the audience/user-list commands, `--geo-target-constant`,
`--language-constant`, and `--include`. On
`flip-campaign-user-list-to-negative`, `--old-criterion-id` and
`--user-list-id` are paired by position.

**Writing a default value: the auto field-mask trap.** Many update
subcommands build their `update_mask` with
`google.api_core.protobuf_helpers.field_mask(None, obj._pb)`, which only sees
NON-default values. A proto3 bool set to `False` or a string set to `""` is
indistinguishable from "untouched", so the mask comes back empty and the
mutate reports success while changing nothing. `set-conversion-action-secondary`
(`primary_for_goal = False`) and `clear-campaign-tracking-template`
(`tracking_url_template = ""`) therefore append their mask paths explicitly —
do the same in any new subcommand that writes a zero/false/empty value, and
read the field back after `--execute` to confirm.

**`update-target-roas` vs `set-bidding --target-roas`.** They write different
arms of the `campaign_bidding_strategy` oneof: `set-bidding` writes
`maximize_conversion_value.target_roas`, `update-target-roas` writes
`target_roas.target_roas`. Oneof arms are mutually exclusive, so running
`set-bidding` against a campaign that uses the standalone TARGET_ROAS
strategy (common on standard Shopping) silently switches its strategy type.
Check `campaign.bidding_strategy_type` first and pick the matching command.

**`set-final-url-suffix` vs the tracking template.** A campaign-level
`tracking_url_template` override (often written by a third-party
attribution tool) can carry only that tool's parameters and no `utm_*`, which
makes your storefront's own attribution file those paid clicks as organic.
`final_url_suffix` is appended to the landing URL independently of the
template, so it restores UTMs without touching the template. All
`--campaign-id`s go in one request, so validation covers every campaign type
before anything commits. `clear-campaign-tracking-template` is kept as a
**documented dead end**: in practice Google rejects an empty template with a
`TOO_SHORT` error even with an explicit mask, so "fall back to the
account-level template" is not reachable through mutate. Use the suffix
instead.

`end-experiment` has no `validate_only` mode at all — the API call itself
isn't dry-runnable, so `--execute` is the *only* thing standing between a
bare invocation and actually ending a real experiment. Confirm the
experiment id/status with a GAQL read first.

**How the detail and structure scripts report partial failure.** Both
fetch and commit each grain separately, so one broken grain doesn't lose the
others. Their `sync_log` platforms are `google_detail` and
`google_structure`:

| Script | Unit of failure | `sync_log` status |
|---|---|---|
| `google_ads_detail_sync.py` | each grain × ≤30-day window | `degraded` if some windows failed but rows were written; `error` if windows failed **and** the run wrote 0 rows in total |
| `google_ads_structure_sync.py` | each grain | `degraded` on any grain failure, **even if every grain failed** |

Both exit with code 1 on any failure. Check `last_sync_status` for
`degraded` rather than assuming a run either fully succeeded or fully
failed.

Structure `--only` grain names are `campaigns`, `asset_groups`, `assets`
(which writes `google_asset_group_assets`), `listing_filters`, and
`conversion_actions`.

## Performance Max images: `google_ads_pmax_images.py`

Write-capable, dry-run by default, same safety model as `google_ads_mutate.py`
(it imports that module's client and credentials, so no new env vars).

```bash
python google_ads_pmax_images.py list                      # asset groups + image counts
python google_ads_pmax_images.py add --asset-group-id 1000000000001 --dir creative/spring --pattern "*.jpg"
python google_ads_pmax_images.py add --asset-group-id 1000000000001 --dir creative/spring --pattern "*.jpg" --execute
python google_ads_pmax_images.py remove --asset-group-id 1000000000001 --asset 2000000000001:SQUARE_MARKETING_IMAGE
```

- `add` sends every asset create and asset-group link in ONE `mutate` with
  temporary resource names, so validation is atomic: either the whole batch
  would succeed or none of it does. `--execute` commits.
- The aspect ratio picks the field: about 1.91:1 (width 600 or more) is
  `MARKETING_IMAGE`, 1:1 (300 or more) `SQUARE_MARKETING_IMAGE`, 4:5 (480 or
  more) `PORTRAIT_MARKETING_IMAGE`. Other ratios and files over 5 MB are
  skipped with a message.
- Trap: PMax allows 20 images per asset group in total, across the three
  fields combined, not 20 per field. `add` counts the existing images first and
  refuses a batch that would pass the cap.
- Trap: asset names are the file stem, so re-adding the same files fails on a
  duplicate name. `remove` only unlinks; the asset stays in the library.
- `tests/test_google_ads_pmax_images.py` covers classification, image-size
  parsing, skip rules, the combined cap and the dry-run defaults.

## Audit: `google_ads_audit.py`

A read-only report on the account, in five areas: tracking (auto-tagging,
`{lpurl}` and ValueTrack placeholders in every tracking template, final URL
suffix UTMs and the GA4 channel they'd produce, hard-coded `gclid`/`utm_` in
ad URLs), conversion actions, reconciliation, structure and hygiene, and
trends, plus account access. Findings come first, ranked CRITICAL → INFO, each
with evidence, the fix and who makes it. Also available as the
`google-ads-audit` skill (`.claude/skills/google-ads-audit/SKILL.md`).

```bash
python google_ads_audit.py              # stdout + reports/google_ads_audit/<date>.md
python google_ads_audit.py --no-api     # warehouse-only checks
```

| Flag | Env default | Meaning |
|---|---|---|
| `--no-api` | | skip the Google Ads API; warehouse checks only |
| `--out PATH` | | report path (default `reports/google_ads_audit/<date>.md`) |
| `--brand-regex RE` | `AUDIT_BRAND_REGEX` | brand terms, case-insensitive. Empty: no brand vs non-brand split |
| `--allowed-domains a.com,b.com` | `AUDIT_ALLOWED_DOMAINS` | email domains allowed Standard/Admin access. Empty: the outsider check is skipped |
| `--campaign-prefix P` | `GOOGLE_ADS_CAMPAIGN_PREFIX` | your naming prefix; short-lived campaigns without it are flagged as possible takeover residue. Empty: every campaign that lived ≤ 2 days |
| `--api-identity EMAIL` | | the Google user the API runs as; enables the check that it holds Read only or Standard, not Admin |
| `--min-waste N` | | list zero-conversion search terms with at least $N of 30-day spend (default 25) |

It always exits 0: it is a report, not a health check.

**Read-only by construction.** The only service it calls is
`GoogleAdsService.search_stream`, every query passes through `_gaql()`, which
refuses anything but a GAQL `SELECT`, it never imports
`google_ads_mutate.py`, and the warehouse is opened with
`db.connect_readonly()`. The Google Ads API has one OAuth scope for reads and
writes, so this guarantee is the code's, not the token's;
`tests/test_google_ads_audit.py` pins it.

**Warehouse inputs.** `ad_metrics` (core connector), `google_search_terms`,
`google_conversion_actions_daily` and `google_shopping_products`
(`google_ads_detail_sync.py`), `ga_metrics` ([ga4.md](ga4.md)) and Shopify
`orders`. A missing table reads as empty and is listed in one INFO finding.
If the warehouse also holds Triple Whale tables (`tw_ads_daily`,
`tw_attribution_daily`, created by a sync this repo doesn't ship), spend is
reconciled against them by day and month and campaign ROAS is compared per
attribution model; without them those sections are left out.

**Traps.**

- **"Primary" is not "counted".** The Conversions column (and smart bidding)
  uses `include_in_conversions_metric`. An action can be `primary_for_goal`
  for a goal no campaign uses and count for nothing; the audit lists those
  separately.
- **Two counted purchase actions double-count every order**, and bidding
  optimizes to the double count. Keep one purchase source primary.
- **Impression share is a Search/Shopping auction metric.** PMax campaigns
  are skipped in the budget/rank-lost checks.
- **Google-reported revenue runs above GA4's Google channels** (data-driven
  attribution, view-through, cross-device, consent modelling). The audit
  flags a month only above 1.5×; don't set budgets from Google ROAS alone.
- **Takeover residue.** A hijacked account often leaves conversion actions
  with foreign-script names (sometimes counted) and campaigns that ran a day
  or two. Both are flagged; removing the attacker's users and actions is a
  manual job in the UI.

## Tables

- `ad_metrics` (core, shared across platforms — see the main [README](../README.md#mcp-tools))
- `google_search_terms`, `google_keywords`, `google_paid_organic`,
  `google_conversion_actions_daily`, `google_campaign_devices`,
  `google_shopping_products`, `google_pmax_search_themes` (detail)
- `google_campaigns`, `google_asset_groups`, `google_asset_group_assets`,
  `google_asset_group_listing_filters`, `google_conversion_actions` (structure)

## Notes

A few grains carry real gotchas — check these before writing a query or a
cross-table rollup:

- **`google_pmax_search_themes` isn't populated by a default run.** It's
  window-aggregated rather than date-keyed, so `google_ads_detail_sync.py`
  only fetches it when named explicitly via `--only` together with an
  aligned `--start`/`--end` window — running the script bare skips it
  silently. Like every detail grain, the window is split into ≤30-day
  chunks, so a 90-day `--start`/`--end` is stored as **three consecutive
  windows**, not one aggregate. Only `ENABLED` Performance Max campaigns are
  queried. Never `SUM` across overlapping windows.
- **Structure snapshots skip removed objects.** `google_campaigns` excludes
  `REMOVED` campaigns, and `google_keywords` (detail) excludes `REMOVED`
  criteria. A Quality Score of 0 is stored as `NULL`.
  `google_asset_group_listing_filters` snapshots **Performance Max** listing
  groups only. Standard Shopping listing-group trees (the ones
  `build-shopping-tier-subdivision` edits) aren't snapshotted.
- **`google_paid_organic` has no money columns.** `cost_micros`,
  `conversions`, and `conversions_value` all error against this view; it's
  clicks/impressions only, for paid-vs-organic overlap.
- **A few grains publish later than the default lookback window reaches.**
  `google_paid_organic` in particular tends to lag several days behind the
  others, so it has a 10-day floor. `google_ads_detail_sync.py`'s `LAGGING_GRAINS` dict gives such a
  grain its own wider minimum lookback so a slow-to-publish date gets more
  chances to land before it ages out of every future run's window — without
  it, a date that Google hasn't published yet by the last run still inside
  the default window is dropped permanently, even though the data shows up
  eventually and a manual re-pull for that date would succeed. If you add a
  grain that behaves this way, add it to `LAGGING_GRAINS` rather than
  widening the connector's default `--days`, which would cost every other
  grain extra API calls it doesn't need.
- **`google_conversion_actions_daily` restates for weeks, so it re-pulls a
  35-day window every run.** Conversions are credited back to the date of
  the ad interaction and keep arriving for the length of each action's
  click-through window (commonly 30 days, up to 90). A row pulled a few days
  after its date is an early snapshot of a still-growing total, and with only
  the default lookback it would freeze there and permanently understate
  conversions — a plausible-looking number, not an error. It is in
  `LAGGING_GRAINS` with a 35-day floor; raise it if your conversion actions
  use a longer click-through window.
- **How a `LAGGING_GRAINS` floor is applied.** The floor is measured back
  from `--end`, and it only ever *widens* a window: the effective start is
  the earlier of your `--start` (or `today − --days`) and `end − floor`, so
  an explicit backfill that already reaches further back is untouched. The
  widened window is then split into ≤30-day chunks like every other grain,
  so a plain daily run makes **two** requests for
  `google_conversion_actions_daily` (36 days inclusive: a 30-day and a 6-day chunk) and one for
  each non-lagging grain. Re-pulled rows are `INSERT OR REPLACE`d on the full
  primary key, so the overlap overwrites rather than duplicates.
- **Never sum `google_conversion_actions_daily.conversions` with
  `ad_metrics`** — the two attribute the same conversions differently, and
  adding them double-counts.
- **`all_conversions` (wherever it appears) is diagnostic-only.** It's
  dominated by page-view and engagement micro-actions: a single campaign-day
  can post hundreds of `all_conversions` while `conversions` stays 0. Report
  `conversions`/`conversions_value` instead, and use
  `google_conversion_actions_daily` to see which actions feed them.
- **`search_impression_share`, its two lost-share columns, and
  `search_click_share` are `NULL`, never `0`, on any channel type other than
  `SEARCH`/`SHOPPING`** (Performance Max, Display, Video, and so on, which
  run no search auction) — Google returns a meaningless `0` for those, and
  `warehouse/connectors/google_ads.py` maps it to `NULL` so it can't be
  averaged in as a real zero. On Search/Shopping campaigns, which DO run a
  search auction, a real `0.0` is stored as `0.0`, not `NULL` — don't
  reintroduce a blanket "any 0 means not applicable" check, that silently
  discards genuine zero-share days on exactly the campaign types where the
  metric matters. Some accounts have also been observed getting a hard
  `0.0/0.0/0.0` triple back from Google on a day with real impressions,
  which the connector detects (impression share + budget-lost + rank-lost
  should sum to ~1.0 on any real day) and stores as `NULL` rather than as a
  fabricated collapse.
- **`google_ads_mutate.py` needs the account's permission tier — not the
  OAuth scope — raised to Standard or Admin.** The Google Ads API has exactly
  one OAuth scope (`https://www.googleapis.com/auth/adwords`) covering both
  read and write, so the same refresh token used for every read-only script
  above also works here with no re-auth. But a Read-only permission tier on
  the account itself rejects mutate calls even with `validate_only=True` —
  validation happens server-side against the live account, so the tier check
  runs before anything is validated, not just before anything is committed.
- **Standard Shopping and Performance Max use two *different* objects for a
  listing-group tree, and a case-value index enum with the SAME member names
  but a DIFFERENT underlying type on each.** PMax uses
  `AssetGroupListingGroupFilter` (`AssetGroupListingGroupFilterService`,
  `ListingGroupFilterCustomAttributeIndexEnum`, filter types
  `SUBDIVISION`/`UNIT_INCLUDED`/`UNIT_EXCLUDED`) — that's what
  `build-tier-subdivision`/`add-pmax-tier-include` operate on. Standard
  Shopping uses `AdGroupCriterion.listing_group`
  (`AdGroupCriterionService`, `ProductCustomAttributeIndexEnum`, types
  `SUBDIVISION`/`UNIT` only, with exclusion expressed as
  `ad_group_criterion.negative = true` on a `UNIT` leaf rather than a
  dedicated type) — that's `build-shopping-tier-subdivision`/
  `add-shopping-tier-include`. Passing the PMax enum's member name into the
  standard-Shopping object (or vice versa) 400s with `INVALID_ENUM_VALUE`
  even though both enums expose identical-looking `INDEX0`..`INDEX4` members.
  Don't try to share one enum lookup between the two object families.
- **A subdivision's "everything else" catch-all node needs its `case_value`
  oneof explicitly selected with NO value set — neither leaving it untouched
  nor setting an empty string works.** Leaving `case_value` completely
  untouched is rejected as `REQUIRED` (Google needs the oneof arm chosen even
  for "no case"); for the `product_brand` oneof arm specifically, setting an
  *empty* `.value` is separately rejected as `TOO_SHORT` (it validates as a
  real brand-name string). The working fix, used in
  `build_shopping_tier_subdivision`, is the raw-protobuf escape hatch
  `root.listing_group.case_value.product_brand._pb.SetInParent()` — it
  selects the oneof arm as present without populating its value field. This
  is the same class of `._pb` escape hatch this repo already uses elsewhere
  for `field_mask` construction; it's not intuitive from the proto-plus
  Python API surface alone.
- **`Audience.dimensions` (used by `add-audience-user-lists`/
  `remove-audience-segment`) is a repeated field with no server-side
  append/remove — an update always REPLACES the whole list.** Both
  subcommands read the existing audience first, deep-copy every dimension
  the API returns via `new_dim._pb.CopyFrom(dim._pb)` (proto-plus repeated
  *message* fields have no `.add()`; each element must be built standalone
  and appended via `.append()`), and only then mutate the
  `audience_segments` dimension before writing the complete result back —
  age/gender/interest/custom-audience dimensions already on the audience are
  preserved untouched.
- **Flipping an existing `CampaignCriterion`'s `negative` flag in place
  fails with `IMMUTABLE_FIELD`.** Google treats a campaign+`user_list` pair
  as the criterion's identity, so creating a negative criterion for a
  `user_list` already attached to the campaign as a positive one is rejected
  as an illegal update-via-create. `flip-campaign-user-list-to-negative` works
  around this the same way `replace-filter` handles listing-group filters:
  remove the old criterion and create a fresh negative one, in ONE atomic
  `mutate` batch.

## Tests

`tests/test_google_ads_detail_sync.py`, `tests/test_google_ads_structure_sync.py`,
`tests/test_google_ads_connector.py`, `tests/test_google_ads_mutate.py`, `tests/test_google_ads_pmax_images.py`,
`tests/test_google_ads_audit.py` (audit checks, the optional settings, a
warehouse without Triple Whale tables, and the read-only guarantees)

`tests/test_google_ads_mutate.py` also pins that the subcommands writing a
proto3 default (`set-conversion-action-secondary`,
`clear-campaign-tracking-template`) and the single-oneof-arm
`update-target-roas` append their mask paths explicitly rather than relying
on the auto field-mask helper, and that `set-final-url-suffix` sends every
campaign in one request.

`CreatePmaxCampaignTests` drives `create-pmax-campaign` against a mocked
client with canned GAQL rows. It pins the single validate-only mutate, the
operation order (budget → campaign → criteria → brand assets → shared sets →
asset group → asset links → signals → listing tree), the PAUSED status and
non-shared budget, the `ADVERTISER`-only asset filters, the include /
everything-else leaves, and the exits on a non-PMax or ambiguous source. It
also covers `--execute` turning validate-only off, brand assets being skipped
when the source has brand guidelines off, and `--source-asset-group-id`
choosing between several enabled asset groups.

`tests/test_google_ads_detail_sync.py` pins the `LAGGING_GRAINS` floors:
`google_paid_organic` widens a one-day run back 10 days, the
`google_conversion_actions_daily` floor is at least 30 days and widens a
one-day run to `end − 35`, and non-lagging grains keep the requested window.
