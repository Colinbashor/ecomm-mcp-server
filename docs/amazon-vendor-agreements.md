# Amazon vendor funding agreements (local config)

Your Vendor Central funding agreements set what Amazon deducts from your payments: co-op, damage
and freight allowances, Subscribe & Save funding, and cost-support true-ups. This page describes
the local file that records their terms and how each kind maps to warehouse data. The vendor
connectors themselves are on [amazon-vendor.md](amazon-vendor.md).

> **The terms are Amazon confidential** under the vendor agreement. They live only in
> `vendor_agreements.json` at the repo root, which is **gitignored**. The committed
> `vendor_agreements.example.json` holds placeholders only. Never paste real rates, agreement
> numbers or ASIN lists into a tracked file, a doc, a commit message or an issue.

## Files

| File | Tracked | What |
|---|---|---|
| `vendor_agreements.json` | **no** (`.gitignore`) | the real terms, one object per agreement |
| `vendor_agreements.example.json` | yes | template with placeholder values; every kind appears once |
| `warehouse/vendor_agreements.py` | yes | `load()` (validates), `active_on(day, vendor_code)`, `accrual_pct(day, basis, vendor_code)` |

Setup on a new machine: copy the example to `vendor_agreements.json` and transcribe the terms
from the agreement emails (Vendor Central sends each one as an "I agree" email). `load()`
raises `FileNotFoundError` naming the template when the file is missing, or returns `[]` with
`required=False`. Nothing reads the file on a schedule yet.

## Schema

| Field | Kinds | Meaning |
|---|---|---|
| `id` | all | Amazon's agreement number (string) |
| `kind` | all | `accrual`, `promo_funding` or `margin_guarantee` |
| `title` | all | the agreement title as Amazon wrote it |
| `basis` | all | `accrual`: `net_receipts_cost` or `total_receipts_cost`; `promo_funding`: `actual_promo_activity`; `margin_guarantee`: `net_ppm` |
| `rate_pct` | accrual only | **percent**, as the agreement states it (7.5 means 7.5 %). Must be between 0 and 100 exclusive |
| `guaranteed_net_ppm_pct` | margin_guarantee only | the guaranteed net PPM, in percent |
| `asins` | margin_guarantee (required) | qualifying ASINs |
| `product_groups` | optional | the agreement's product-group filter |
| `start`, `end` | all | term, `YYYY-MM-DD`, inclusive |
| `auto_renew` | all | `true` when the text says it renews for further one-year periods |
| `settlement` | all | e.g. `deduct_from_payment` |
| `cadence` | all | `monthly`, `quarterly` or `on_invoice` |
| `dispute_window` | optional | free text, e.g. "N days from the invoice". After it closes, you waive the right to dispute |
| `vendor_codes` | all | the agreement's distributor (vendor code) filter |
| `notes` | optional | anything else, e.g. Amazon's right to cancel on notice |

Unknown keys are kept in `Agreement.extra` and are not rejected. Validation rejects a wrong
basis for the kind, a rate outside 0–100, a margin guarantee without ASINs, `end` before
`start`, and duplicate ids.

## How each kind maps to warehouse data

- **accrual × `net_receipts_cost`** (co-op, damage allowance): the rate applies to Amazon's
  receipts at cost, net of returns to vendor. The closest measured basis is
  `amazon_vendor_inventory_daily_total.net_received_inventory_cost`, summed over the accrual
  month (`MANUFACTURING`/`RETAIL`). It covers your brand's ASINs under every vendor code, which is
  slightly wider than an agreement filtered to particular codes. A rougher proxy is PO receipts:
  `amazon_vendor_po_item_status.received_quantity × amazon_vendor_po_items.net_cost`.
- **accrual × `total_receipts_cost`** (freight allowance): receipts at cost **before** returns to
  vendor. No report gives it directly. PO receipts at cost are the proxy.
- **promo_funding** (Subscribe & Save): no rate. Amazon invoices the actual promotional activity,
  so the only check is the deduction itself against S&S volume.
- **margin_guarantee** (cost support): Amazon computes a quarterly Actual Margin Amount on the
  listed ASINs. If it is below the guaranteed share of net PPM, you pay the difference. Estimate
  it from `amazon_vendor_net_ppm_daily` (revenue-weighted by `amazon_vendor_sales_daily`
  shipped revenue) over the term, for the listed ASINs only. This is an estimate: Amazon's
  "Actual Margin Amount" is defined in its Agreement Definitions document, not by this report.

`accrual_pct(agreements, day, basis, vendor_code)` sums the rates on one basis that cover a day.
Example with placeholder rates: co-op 5 % + damage 2.5 % on `net_receipts_cost` gives 7.5. Multiply
by the basis for that month to get the expected deduction, then compare with what Amazon actually
deducted.

## Traps

1. **Auto-renewal is assumed, not known.** `covers()` treats an auto-renewing agreement as active
   after its written `end`. Non-renewal or cancellation notice (each agreement's text says who
   may give it and how far ahead; record it in `notes`) reaches you by email, not through any API. `renewed_on(day)` tells you when a result
   leans on that assumption.
2. **Record past agreements too.** If the file holds only the agreements current today, and some
   of them started partway through the year, an expected-deduction figure for an earlier month
   misses whatever agreement was in force then. Add older agreements to the file before
   estimating history.
3. **Vendor codes.** An agreement can name several vendor codes while the vendor token sees POs
   for only one. The Vendor Orders API returned 0 POs for the other codes, and for a made-up code
   too, so the filter cannot tell "no orders" from "not authorized" (verified 2026-12-01). Compare
   the inventory report's open-PO units (any code) with the open units of the code you see before
   concluding the others are idle.
4. **Percent, not fraction.** `rate_pct` and `guaranteed_net_ppm_pct` are percents. The net PPM
   report stores a **fraction** (`net_ppm_frac`, 0.4958). Divide by 100 before comparing.

## Tests

`tests/test_vendor_agreements.py` never reads the real file. It covers: the example parses and
covers every kind; the real file is gitignored and untracked; validation errors (rate range,
basis per kind, margin guarantee fields, dates, `auto_renew` type, duplicate ids); unknown keys
being kept; term coverage with assumed renewal and without; rate sums by basis and vendor code.
