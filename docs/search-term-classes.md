# Search-term classes (brand / competitor / non-brand)

One rule set sorts every shopper search term into a class, so spend and sales
can be split the same way everywhere: Amazon Ads search terms, Google Ads
search terms, Brand Analytics and the AMC queries.

| Class | Meaning |
|---|---|
| `brand` | your brand's names and misspellings |
| `competitor` | another brand's name |
| `non_brand` | everything else: category terms such as `trail shoes`, `rain jacket` |
| `own_asin` | the "term" is one of your ASINs: a product-page placement on your own page |
| `other_asin` | any other ASIN: a product-page placement on another product's page |
| `no_search_term` | empty (Sponsored Display, Sponsored Brands traffic, browse placements) |

Competitor terms also get **`competitor_brand`**, the competitor's name as
written in the rules: the first brand whose patterns match. It is NULL for
every other class.

ASIN terms also get **`target_brand`** and **`target_kind`**: whose product
page the ad ran on, when an optional `amazon_asin_brands` table (`asin`,
`brand`, `status = 'ok'`) exists, for example one you fill from the SP-API
Catalog Items API. `target_brand` uses the same names as `competitor_brand`
(every catalog spelling the patterns match reads as one name; accents and dots
are ignored, so `Café` matches `cafe`); your own brand reads as `brand_name`
from the rules; any other brand keeps the catalog's spelling. `target_kind` is
`own`, `competitor`, `other`, or `unknown` (not looked up, or no table). An
`other_asin` page whose catalog brand is your own becomes **`own_asin`**: the
`own_asins` list misses ASINs you have never advertised.

First match wins in that order (ASINs, then brand, then competitor), so
`acme vs rivalco` is `brand`. Patterns match whole words in the lower-cased,
trimmed term: with `acme` in the brand list, `pacmen` is not the brand.

## Setup

The rules are **your** brand and competitor list, so they are local and
gitignored, like `.env`:

```bash
cp warehouse/search_term_classes.example.json warehouse/search_term_classes.json
# edit brand_name, brand, competitor
python -m warehouse.search_term_class --refresh-asins   # own_asins from amazon_ad_products
python -m warehouse.search_term_class "acme trail shoes" "rivalco boots"   # try terms
python search_term_class_views.py [--dry-run]
```

`SEARCH_TERM_CLASSES=/path/to/rules.json` points everything at another file.
Without a rules file, `search_term_class_views.py` stops with an error naming
the example, and `amc_runner.py` skips the queries that use the macros (it
prints which) and runs the rest.

## Where it lives

| Piece | Role |
|---|---|
| `warehouse/search_term_classes.json` | **your rules** (gitignored): `brand_name` (display name), `brand` patterns, `competitor` as `{name: [patterns]}`, `own_asins` |
| `warehouse/search_term_classes.example.json` | the template, with a fictional brand |
| `warehouse/search_term_class.py` | `classify(term)` and `competitor_brand(term)` in Python; `sql_case(col)` / `sql_competitor_case(col)` the same rules as AMC SQL `CASE`s (`RLIKE`); `--refresh-asins` |
| `amc_runner.py` | expands `{{term_class(<column>)}}` and `{{competitor_brand(<column>)}}` in `amc_queries/*.sql` before sending, so AMC classifies terms **before** its privacy threshold drops small ones |
| `search_term_class_views.py` | nightly: classifies every distinct term in the warehouse into `search_term_classes` and rebuilds the views below |

**Editing the rules.** Add a lower-case word or regex fragment to `brand`, or
to a competitor's list (a new competitor is a new `"Name": [patterns]` entry;
order matters only when two brands' patterns could match one term). No quotes
and no backslashes: the same text runs in Python `re` and AMC `RLIKE`; use `?`
for optional characters, e.g. `north ?peak`. Then run
`search_term_class_views.py` (or wait for the nightly run). AMC queries that
use the macro get a new SQL hash, so their next run re-runs the current window;
older AMC windows keep the classes they were run with.

`own_asins` comes from the ASINs your Sponsored Products ads advertise
(`amazon_ad_products`, from `amazon_ads_detail_sync.py`). Add ASINs you have
never advertised by hand, and refresh after the catalog changes.

## Tables and views

| Name | Kind | Notes |
|---|---|---|
| `search_term_classes` | table | `search_term` = `LOWER(TRIM(term))`, `term_class`, `competitor_brand`, `target_brand`, `target_kind`, `rules_sha`, `built_at`. Dropped and rebuilt each run |
| `amazon_ad_search_terms_classified` | view | `amazon_ad_search_terms` + `term_class` (Sponsored Products search-term report) |
| `google_search_terms_classified` | view | `google_search_terms` + `term_class` |
| `search_term_class_daily` | view | `source` (`amazon_ads` / `google_ads`) x `date` x `term_class` x `competitor_brand` x `target_brand` x `target_kind`: impressions, clicks, spend, conversions, sales, terms |
| `amc_ntb_by_search_term_classified` | view | AMC new-to-brand by search term + class (once that AMC table exists) |
| `amc_search_term_path_classified` | view | AMC first-click search-term paths + class (once loaded) |

Join any other table on `LOWER(TRIM(term)) = search_term_classes.search_term`.
A term that appeared after the last rebuild has no row yet; the views show it
as `no_search_term` until the next run.

AMC queries using the classes: `term_class_performance` (ad type x class),
`term_class_by_placement` (x placement x match type),
`competitor_term_performance` (ad type x competitor name),
`competitor_term_products`, `branded_search_exposure`, `search_path_split` and
`first_ad_to_purchase`; see [amazon-marketing-cloud.md](amazon-marketing-cloud.md).

## Traps

- Short brand misspellings can look generic. Check how a candidate converts
  before adding it to `brand`: one that converts like your brand terms belongs
  there, one that converts like category terms does not.
- Generic product words stay `non_brand` even when one brand owns them in
  shoppers' minds; adding them to a competitor inflates that competitor.
- Amazon's search-term report is Sponsored Products only, with Amazon's 7-day
  attribution; Google's is Search campaigns only. Do not add the two sources'
  sales.

## Status

`sync_log` platform `search_term_class`: `ok` when at least one view was
built, else `degraded`. `warehouse_health.py` expects it nightly once it has
logged.

## Tests

`tests/test_search_term_class.py` (classes, whole-word matching, macro, SQL
patterns equal to the Python ones, rule safety, the missing-file error, the
example file, brand grouping) and `tests/test_search_term_class_views.py`
(lookup table, views, missing sources, full rebuild). `tests/conftest.py`
points every test at the fictional `tests/search_term_classes.test.json`, never
at your own rules.
