---
name: google-ads-audit
description: Read-only audit of the Google Ads account this warehouse syncs. Use for "audit our Google Ads", "is Google tracking / gclid / UTMs right", "which conversion actions count", "does Google match GA4 / Shopify", "are we budget-limited", "brand vs non-brand", "disapproved ads or products", "who has access to the Google Ads account", a weekly Google check, and before/after anyone changes tracking or conversion settings. Never changes the account.
---

# Google Ads audit

`google_ads_audit.py` (repo root) is **read-only by construction**: the only
service it touches is `GoogleAdsService.search_stream`, every query goes
through `_gaql()`, which refuses anything that isn't a GAQL `SELECT`, it never
imports `google_ads_mutate.py`, and the warehouse is opened `mode=ro`.
`tests/test_google_ads_audit.py` pins all of that.

## Run it

```bash
python google_ads_audit.py            # full audit
python google_ads_audit.py --no-api   # warehouse-only checks
python -m pytest tests/test_google_ads_audit.py -q
```

It prints a markdown report and saves it to `reports/google_ads_audit/<date>.md`
(gitignored). It always exits 0: a report, not a health check. Optional
settings, each check skipped while unset:

| Setting | Flag | Used for |
|---|---|---|
| `AUDIT_BRAND_REGEX` | `--brand-regex` | brand vs non-brand search-term split, brand campaigns |
| `AUDIT_ALLOWED_DOMAINS` | `--allowed-domains` | Standard/Admin users outside these email domains |
| `GOOGLE_ADS_CAMPAIGN_PREFIX` | `--campaign-prefix` | short-lived campaigns outside your naming scheme |
| — | `--api-identity` | the API user's own access role |
| — | `--min-waste` | zero-conversion search-term threshold (default $25) |

## What it checks

The report opens with every finding ranked CRITICAL → INFO, each with
evidence, the fix and who makes it, then the supporting tables.

1. **Tracking**: auto-tagging (gclid) on; account, campaign and ad tracking
   templates contain `{lpurl}` and only real ValueTrack / defined `{_custom}`
   parameters; final URL suffix UTMs and the GA4 channel they'd produce;
   hard-coded `utm_`/`gclid` in ad URLs.
2. **Conversion actions**: what feeds the Conversions column is
   `include_in_conversions_metric`, not `primary_for_goal` alone. Flags no
   counted purchase (CRITICAL), two counted purchases (double count), counted
   non-purchase actions (value bidding treats each as revenue), fixed default
   values, one-per-click purchases, last-click models, customer data terms
   (enhanced conversions), and offline-upload health.
3. **Reconciliation**: per full month, Google conversions/revenue vs GA4's
   Google channels (Paid Search, Paid Shopping, Cross-network, Paid Video,
   Display) vs Shopify online orders. If the warehouse also has Triple Whale
   tables (`tw_ads_daily`, `tw_attribution_daily`, not created by this repo),
   spend and campaign ROAS are checked against them too.
4. **Structure & hygiene**: impression share lost to budget / rank
   (Search and Shopping only; PMax has no search auction), enabled campaigns
   with $0 spend, $500+ spend with 0 conversions, PMax asset-group strength,
   RSA ad strength, disapproved / limited ads, Merchant Center products that
   can't serve (`shopping_product`), zero-conversion search terms, negatives,
   brand vs non-brand.
5. **Trends**: ROAS / CPA by campaign, last 30 vs prior 30 and last 90 vs
   prior 90; video / Demand Gen spend with ROAS < 1.
6. **Security**: the API identity's role (Read only or Standard accepted,
   Admin flagged), Standard or Admin users outside the allowed domains,
   conversion actions with foreign-script names, and campaigns that lived
   ≤ 2 days (takeover residue).

Google-reported revenue usually runs well above what GA4 credits to Google
channels. That is attribution, not a bug: don't set budgets from Google ROAS
alone.

## Rules

- **This skill never changes the account.** The Google Ads API has a single
  OAuth scope for reads and writes, so the read-only guarantee is the code's,
  not the token's. Never add a non-SELECT query or a call to
  `google_ads_mutate.py` here.
- To act on a finding through the API, use `google_ads_mutate.py`: run the
  subcommand without `--execute` first (validate-only), and get the user's
  go-ahead before `--execute`.
- Never add Google's conversions or revenue to Shopify sales or to another
  platform's attributed numbers. `all_conversions` is diagnostic only.
- More background: `docs/google-ads.md`.
