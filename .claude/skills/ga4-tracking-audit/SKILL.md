---
name: ga4-tracking-audit
description: Read-only check that GA4 measures purchases and traffic correctly, judged against Shopify orders. Use for "is GA4 tracking right", "why is GA4 missing orders", "GA4 vs Shopify", "did the purchase tag change", "is GA4 double counting", "why did a channel's sessions jump", and a monthly tracking check. Never changes GA4, Shopify or the warehouse.
---

# GA4 tracking audit

`ga4_tracking_audit.py` (repo root) opens the warehouse read-only and calls
the GA4 Data API and Shopify Admin GraphQL with reads only. The only file it
writes is its own report.

## Run it

```bash
python ga4_tracking_audit.py                                # last full month
python ga4_tracking_audit.py --months 2025-01,2026-11       # specific months
python ga4_tracking_audit.py --no-api                       # warehouse-only
python -m pytest tests/test_ga4_tracking_audit.py -q
```

Report: `reports/ga4_audit/<date>.md` (gitignored); always exits 0. Options:
`--since YYYY-MM` (monthly history start, default three years back),
`--weeks`, `--sample`, `--capture-low` / `--capture-high` (default
0.80–0.92), `--jump`, `--engagement-drop`. `SHOPIFY_EXCLUDE_SOURCES`
(optional) leaves order sources such as migrated imports out of "online".

## Read the report

1. **Monthly capture**: GA4 purchases ÷ Shopify online orders (`source` web or
   checkout_next). 0.80–0.92 is typical: consent declines and ad blockers
   hide some buyers. Below the band = purchase tag losing orders; above 1.0 =
   double firing. The revenue column is context only.
2. **Weekly capture**: the same ratio by ISO week, so a broken tag shows within
   days. One borderline week is noise; two or more out, or anything under
   0.6, is real.
3. **Transaction match**: each GA4 `transactionId` joined to its Shopify order
   (order name or numeric id). Expect ~100% matched. *Ids counted more than
   once* = duplicate purchase events. *Value definition* = which Shopify field
   GA4's value equals to the cent (total, total minus tax, subtotal, total
   minus shipping); a change from one month to the next means the tag changed.
4. **Channel and engagement drift**: a channel whose sessions at least doubled
   with no purchase lift (untagged links, bot or junk traffic), and
   month-over-month engagement-rate drops of 15+ points.

## When something flags

1. Confirm it with the evidence the report gives (week, month, value field).
2. Record a new finding as a dated note: when, what, evidence, and the effect
   on GA4 numbers.
3. **Never "fix" GA4 numbers in the warehouse.** `ga_*` mirrors GA4.
   Corrections belong in GA4 or the site's tags; analyses should exclude or
   annotate the affected dates.
4. Tell the user what changed, when, and who would fix it.

Use Shopify for orders and revenue; use GA4 for traffic, landing pages,
funnel and product-view behaviour.
