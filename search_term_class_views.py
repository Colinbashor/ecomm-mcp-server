"""Search-term classes in the warehouse: brand / competitor / non-brand.

SQLite has no regex, so the classes (warehouse/search_term_classes.json, the
same rules the AMC queries use) are applied in Python to every distinct search
term the warehouse holds and stored in a lookup table; the views join to it.
No API calls. docs/search-term-classes.md.

  search_term_classes                 table: lower(trim(term)) -> term_class, competitor_brand
  amazon_ad_search_terms_classified   view:  amazon_ad_search_terms + term_class
  google_search_terms_classified      view:  google_search_terms + term_class
  search_term_class_daily             view:  source x date x term_class x competitor_brand: spend, sales...
  amc_ntb_by_search_term_classified   view:  amc_ntb_by_search_term + term_class (if loaded)
  amc_search_term_path_classified     view:  amc_search_term_path + term_class (if loaded)

    python search_term_class_views.py            # rebuild; logs sync_log 'search_term_class'
    python search_term_class_views.py --dry-run  # class counts; write nothing
"""
from __future__ import annotations

import argparse
import hashlib
import sys

from warehouse import db
from warehouse import search_term_class as stc

PLATFORM = "search_term_class"

# (table, term column) read for distinct terms; tables that do not exist yet
# are skipped (the AMC ones appear after the first AMC run).
SOURCES = (
    ("amazon_ad_search_terms", "search_term"),
    ("google_search_terms", "search_term"),
    ("amazon_ba_search_terms", "search_term"),
    ("amc_ntb_by_search_term", "customer_search_term"),
    ("amc_search_term_path", "customer_search_term"),
)

DDL = """
CREATE TABLE IF NOT EXISTS search_term_classes (
    search_term TEXT PRIMARY KEY,   -- lower(trim(term)); join on that
    term_class  TEXT NOT NULL,      -- no_search_term/own_asin/other_asin/brand/competitor/non_brand
    competitor_brand TEXT,          -- the competitor's name when term_class = 'competitor'
    target_brand TEXT,              -- ASIN terms: whose product page (amazon_asin_brands, optional), grouped
    target_kind TEXT,               -- ASIN terms: own | competitor | other | unknown (not looked up)
    rules_sha   TEXT NOT NULL,      -- sha256 of search_term_classes.json when classified
    built_at    TEXT NOT NULL
);
"""

KEY = "LOWER(TRIM({col}))"

# (view name, SQL, table it needs). Join key is LOWER(TRIM(term)).
VIEWS: list[tuple[str, str, str]] = [
    ("amazon_ad_search_terms_classified", """
SELECT s.*, COALESCE(c.term_class, 'no_search_term') AS term_class, c.competitor_brand,
  c.target_brand, c.target_kind
FROM amazon_ad_search_terms s
LEFT JOIN search_term_classes c ON c.search_term = LOWER(TRIM(s.search_term))
""", "amazon_ad_search_terms"),
    ("google_search_terms_classified", """
SELECT s.*, COALESCE(c.term_class, 'no_search_term') AS term_class, c.competitor_brand,
  c.target_brand, c.target_kind
FROM google_search_terms s
LEFT JOIN search_term_classes c ON c.search_term = LOWER(TRIM(s.search_term))
""", "google_search_terms"),
    ("amc_ntb_by_search_term_classified", """
SELECT s.*, COALESCE(c.term_class, 'no_search_term') AS term_class, c.competitor_brand,
  c.target_brand, c.target_kind
FROM amc_ntb_by_search_term s
LEFT JOIN search_term_classes c ON c.search_term = LOWER(TRIM(s.customer_search_term))
""", "amc_ntb_by_search_term"),
    ("amc_search_term_path_classified", """
SELECT s.*, COALESCE(c.term_class, 'no_search_term') AS term_class, c.competitor_brand,
  c.target_brand, c.target_kind
FROM amc_search_term_path s
LEFT JOIN search_term_classes c ON c.search_term = LOWER(TRIM(s.customer_search_term))
""", "amc_search_term_path"),
]

# Daily totals per class across the two ad platforms with search-term reports.
# Amazon = Sponsored Products search-term report (purchases/sales = Amazon's
# 7-day attribution); Google = conversions/revenue as Google reports them.
DAILY_PARTS = {
    "amazon_ad_search_terms_classified": """
SELECT 'amazon_ads' AS source, date, term_class, competitor_brand, target_brand, target_kind,
  SUM(impressions) AS impressions, SUM(clicks) AS clicks, SUM(spend) AS spend,
  SUM(purchases) AS conversions, SUM(sales) AS sales, COUNT(DISTINCT search_term) AS terms
FROM amazon_ad_search_terms_classified
GROUP BY date, term_class, competitor_brand, target_brand, target_kind""",
    "google_search_terms_classified": """
SELECT 'google_ads' AS source, date, term_class, competitor_brand,
  NULL AS target_brand, NULL AS target_kind,
  SUM(impressions) AS impressions, SUM(clicks) AS clicks, SUM(spend) AS spend,
  SUM(conversions) AS conversions, SUM(revenue) AS sales, COUNT(DISTINCT search_term) AS terms
FROM google_search_terms_classified GROUP BY date, term_class, competitor_brand""",
}


def rules_sha() -> str:
    return hashlib.sha256(stc.RULES_PATH.read_bytes()).hexdigest()


def _has(conn, name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE name = ?", (name,)).fetchone() is not None


def distinct_terms(conn) -> set[str]:
    terms: set[str] = set()
    for table, col in SOURCES:
        if _has(conn, table):
            for (t,) in conn.execute(
                    f"SELECT DISTINCT {KEY.format(col=col)} FROM {table} WHERE {col} IS NOT NULL"):
                if t:
                    terms.add(t)
    return terms


def asin_brands(conn) -> dict[str, str | None]:
    """ASIN (lower case, as terms are keyed) -> catalog brand, from
    an `amazon_asin_brands` table (asin, brand, status) if you load one,
    e.g. from the Catalog Items API; empty when there is none."""
    if not _has(conn, "amazon_asin_brands"):
        return {}
    return {a.lower(): b for a, b in conn.execute(
        "SELECT asin, brand FROM amazon_asin_brands WHERE status = 'ok'")}


def classify_all(terms: set[str], brands: dict[str, str | None] | None = None
                 ) -> dict[str, tuple[str, str | None, str | None, str | None]]:
    """term -> (term_class, competitor_brand, target_brand, target_kind).
    An ASIN term gets its page's brand; an `other_asin` page whose catalog
    brand is your own becomes `own_asin` (search_term_classes.json's own_asins
    list misses ASINs you have never advertised)."""
    brands = brands or {}
    out = {}
    for t in terms:
        cls, comp = stc.classify(t), stc.competitor_brand(t)
        tb = tk = None
        if cls in ("own_asin", "other_asin"):
            if t in brands:
                tb, tk = stc.brand_group(brands[t])
            else:
                tk = "unknown"
            if cls == "other_asin" and tk == "own":
                cls = "own_asin"
            if cls == "own_asin" and tb is None:
                tb, tk = stc.own_brand_name(), "own"
        out[t] = (cls, comp, tb, tk)
    return out


def build(conn) -> dict:
    classes = classify_all(distinct_terms(conn), asin_brands(conn))
    sha, stamp = rules_sha(), db.now()
    with conn:
        # Full rebuild (a rules change must reach every term, not only new
        # ones); dropped rather than emptied so a new column lands too.
        for name, _, _ in VIEWS:
            conn.execute(f"DROP VIEW IF EXISTS {name}")
        conn.execute("DROP VIEW IF EXISTS search_term_class_daily")
        conn.execute("DROP TABLE IF EXISTS search_term_classes")
        conn.executescript(DDL)
        conn.executemany(
            "INSERT INTO search_term_classes (search_term, term_class, competitor_brand, "
            "target_brand, target_kind, rules_sha, built_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            [(t, *v, sha, stamp) for t, v in sorted(classes.items())])
        conn.execute("DROP VIEW IF EXISTS search_term_class_daily")
        built = []
        for name, body, needs in VIEWS:
            conn.execute(f"DROP VIEW IF EXISTS {name}")
            if _has(conn, needs):
                conn.execute(f"CREATE VIEW {name} AS {body}")
                built.append(name)
        parts = [sql for view, sql in DAILY_PARTS.items() if view in built]
        if parts:
            conn.execute("CREATE VIEW search_term_class_daily AS "
                         + "\nUNION ALL\n".join(parts))
            built.append("search_term_class_daily")
    counts: dict[str, int] = {}
    for c, *_ in classes.values():
        counts[c] = counts.get(c, 0) + 1
    return {"terms": len(classes), "by_class": counts, "views": built}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--dry-run", action="store_true", help="print class counts; write nothing")
    args = ap.parse_args(argv)
    started = db.now()
    conn = db.connect()
    try:
        if args.dry_run:
            counts: dict[str, int] = {}
            for c, _ in classify_all(distinct_terms(conn)).values():
                counts[c] = counts.get(c, 0) + 1
            print(f"{PLATFORM}: dry run - {sum(counts.values())} terms {counts}")
            return 0
        stats = build(conn)
    finally:
        conn.close()
    msg = f"{stats['terms']} terms {stats['by_class']}; views: {', '.join(stats['views']) or 'none'}"
    status = "ok" if stats["views"] else "degraded"
    print(f"{PLATFORM}: {status.upper()} - {msg}")
    db.log_sync(PLATFORM, started, stats["terms"], status, msg)
    return 0


if __name__ == "__main__":
    sys.exit(main())
