# Postscript (SMS)

Subscriber growth and keyword trigger counts from the Postscript public API v2.

**Script:** `postscript_sync.py` (standalone, not part of `run_sync.py`). It owns
its three tables via `ensure_schema()`, so it is safe on a fresh `warehouse.db`.

## What the API does NOT have

Only `/subscribers`, `/keywords` and `/webhooks` exist. There are no campaign,
message, flow or revenue endpoints, so SMS revenue is not available here. Use
your ESP's own SMS attribution (e.g. the Klaviyo connector, if you send SMS
through it) or the Postscript dashboard.

## Setup

Set `POSTSCRIPT_SECRET_KEY` in `.env` (Bearer secret key). Without it the script
exits with a clear message. Optional: `POSTSCRIPT_MAX_PAGES` (default 2000).

## Usage

```bash
python postscript_sync.py                    # last 7 days + keywords
python postscript_sync.py --days 30
python postscript_sync.py --since 2026-01-01 --allow-large   # backfill (slow)
python postscript_sync.py --keywords-only
python postscript_sync.py --with-updates     # weekly: also catch opt-outs
```

## Tables

| Table | Grain | Notes |
|---|---|---|
| `postscript_subscribers` | one row per subscriber (`ps_id`) | No email or phone stored: only `has_email`, `has_phone`, sendable flags, `shopify_customer_id`, `tags` |
| `postscript_subscriber_daily` | date | new subscribers, new promo-sendable, new with a Shopify customer; rebuilt from `created_at` for the window |
| `postscript_keywords_daily` | snapshot date x keyword | `triggered_count` is **cumulative**: the daily delta is the difference of consecutive snapshots |

## Traps

- **Page size is fixed at 25** (`limit` is ignored), so a full pull of a big list
  is tens of thousands of requests. Keep nightly runs to a short `--days`.
- **Only `created_at__gte` and `updated_at__gte` filter.** Any other spelling is
  silently ignored and returns the whole list. The script refuses to continue if
  the first page reports more than `POSTSCRIPT_MAX_PAGES` pages; pass
  `--allow-large` for a deliberate backfill.
- **Pagination** follows `next_cursor` (ordered by `created_at` ascending) and
  stops on a missing cursor or an empty page, never a short one.
- **Opt-outs on older subscribers are invisible to a `created_at` window.**
  `--with-updates` re-pulls by `updated_at` to catch them; it is slow, so run it
  weekly.
- **Keyword snapshots cannot be backfilled.** A missed day is a gap in the delta.
- **Ids:** v2 returns prefixed ids in `id`; `ps_id` is the legacy id. Do not mix
  rows keyed on the two.

## Status

Each grain logs its own `sync_log` platform: `postscript_keywords`,
`postscript_subscribers`. `ok` = rows written, `degraded` = empty pull,
`error` = raised. The exit code is 1 if any grain logged `error`.

## Tests

`tests/test_postscript_sync.py` is hermetic (no network, in-memory database). It
covers: `ensure_schema()` being idempotent; a missing `POSTSCRIPT_SECRET_KEY`
exiting; a bad `POSTSCRIPT_MAX_PAGES` falling back to the default; the row shape
and that no email or phone is stored; the legacy-id fallback; cursor following
that stops on a missing cursor, never on a short page; the guard against an
ignored filter; the daily rebuild; an empty pull logging `degraded`; and a
keyword failure not blocking the subscriber grain.
