---
name: meta-ads-audit
description: Read-only audit of the Meta (Facebook/Instagram) ad account this warehouse syncs. Use for "audit our Meta ads", "are our Meta UTMs / tracking parameters right", "why does Meta show as Paid Other in GA4", "is Meta's ROAS inflated by view-through", "are retargeting sets leaking to prospecting", a weekly Meta check, and before/after anyone changes ad URL parameters. Never changes an ad.
---

# Meta ads audit

`meta_ads_audit.py` (repo root) is **read-only**: GET requests only, and the
warehouse opened `mode=ro`. Run it with a read-only token (`ads_read` +
`read_insights`). It never changes an ad, an ad set or a campaign.

## Run it

```bash
python meta_ads_audit.py            # full audit
python meta_ads_audit.py --no-api   # warehouse-only checks
python -m pytest tests/test_meta_ads_audit.py -q
```

It saves the report to `reports/meta_audit/<date>.md` (gitignored) and always
exits 0. `META_REQUIRED_URL_PARAMS` (comma-separated, optional) names extra
URL parameters every ad must carry, such as an attribution tool's ad-id
parameter.

## What it checks and how to read it

1. **Tracking parameters on every active ad**, grouped by template:
   - **Malformed placeholder**: Meta fills in only well-formed known macros
     (`{{campaign.id}}`, `{{campaign.name}}`, `{{adset.id}}`, `{{adset.name}}`,
     `{{ad.id}}`, `{{ad.name}}`, `{{placement}}`, `{{site_source_name}}`).
     Anything else, such as `{{ad.id}` with a missing brace, arrives as literal
     text in every click.
   - **utm_source not a GA4 social source**: GA4 counts a session as Paid
     Social only when the source is on its social list *and* the medium
     matches `^(.*cp.*|ppc|retargeting|paid.*)$`. Otherwise it lands in Paid
     Other (a combined source such as `FBIG` does this).
   - Missing `utm_source` / `utm_medium` / `utm_campaign`, or a required
     extra parameter.
2. **Hygiene**: active campaigns, ad sets and ads; active ads with $0 spend in
   7 days; ad-set learning status (FAIL = learning limited); the top 5
   campaigns' share of spend.
3. **Delivery and attribution**: campaigns still ACTIVE after their
   `stop_time`; ad sets that include a custom audience with Advantage+
   audience on (the list becomes a suggestion); the 1-day view-through share
   of Meta's purchase value, with ROAS on 7-day click only.
4. **Triple Whale** (only when `tw_ads_daily` / `tw_attribution_daily` exist):
   spend by day and month, flagged when settled periods are more than 1%
   apart, and Meta-reported revenue vs Triple Whale's models.

Fixing a bad `utm_source` without editing ads: in GA4, Admin → Data display →
Channel groups, copy the default group and add a rule sending that source to
Paid Social above Paid Other. It applies to past data in GA4's reports.

## Rules

- **This skill never changes ads.** `meta_ads_mutate.py` exists, but it needs
  an `ads_management` token. Changes are made in Ads Manager by whoever runs
  the account.
- Meta revenue and ROAS are Meta's own attribution. Never add them to
  Shopify sales or other channels' attributed revenue.
- More background: `docs/meta-ads.md`.
