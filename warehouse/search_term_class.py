"""Brand / competitor / non-brand classes for shopper search terms.

One rule set used in two places. It is YOUR brand's list, so it is local and
gitignored: copy search_term_classes.example.json (next to this file) to
search_term_classes.json and edit it, or point SEARCH_TERM_CLASSES at a file.

* AMC queries: `{{term_class(<column>)}}` in an amc_queries/*.sql file expands
  to a SQL CASE expression (amc_runner.py does this before sending the SQL), so
  terms are classified inside AMC, before its privacy threshold drops small
  terms.
* Python: `classify(term)` gives the same answer for local tables such as
  amazon_ad_search_terms; `competitor_brand(term)` names the competitor.
* `{{competitor_brand(<column>)}}` expands to the competitor's name (NULL for
  any other class).

Classes, first match wins:
  no_search_term  NULL or empty (Sponsored Display, SB traffic, browse placements)
  own_asin        the term is one of your ASINs (a product-page placement on your page)
  other_asin      any other ASIN (a product-page placement on someone else's page)
  brand           your brand's names and misspellings
  competitor      another brand's name
  non_brand       everything else (category terms such as "trail shoes")

Patterns match whole words in the lower-cased term. They avoid backslashes so
the same text works in Python `re` and AMC SQL `RLIKE`.

    python -m warehouse.search_term_class --refresh-asins   # own ASINs from amazon_ad_products
    python -m warehouse.search_term_class "rivalco shoes" "acme trail"
"""
from __future__ import annotations

import argparse
import os
import json
import re
import sqlite3
import unicodedata
from functools import lru_cache
from pathlib import Path

RULES_PATH = Path(os.environ.get("SEARCH_TERM_CLASSES")
                  or Path(__file__).with_name("search_term_classes.json"))
EXAMPLE_PATH = Path(__file__).with_name("search_term_classes.example.json")
CLASSES = ("no_search_term", "own_asin", "other_asin", "brand", "competitor", "non_brand")
ASIN_PATTERN = "^b0[0-9a-z]{8}$"
_MACRO = re.compile(r"\{\{\s*term_class\(\s*([A-Za-z_][A-Za-z0-9_.]*)\s*\)\s*\}\}")
_BRAND_MACRO = re.compile(r"\{\{\s*competitor_brand\(\s*([A-Za-z_][A-Za-z0-9_.]*)\s*\)\s*\}\}")


@lru_cache(maxsize=1)
def rules() -> dict:
    if not RULES_PATH.exists():
        raise FileNotFoundError(
            f"{RULES_PATH} not found: copy {EXAMPLE_PATH.name} to search_term_classes.json "
            "and list your brand and competitor terms (docs/search-term-classes.md)")
    data = json.loads(RULES_PATH.read_text(encoding="utf-8"))
    for key in ("brand", "own_asins"):
        if not isinstance(data.get(key), list):
            raise ValueError(f"{RULES_PATH.name}: '{key}' must be a list")
    if not isinstance(data.get("competitor"), dict) or not all(
            isinstance(v, list) and v for v in data["competitor"].values()):
        raise ValueError(f"{RULES_PATH.name}: 'competitor' must be {{brand name: [patterns]}}")
    for name in data["competitor"]:
        if "'" in name or "\\" in name or not name.strip():
            raise ValueError(f"{RULES_PATH.name}: bad competitor name {name!r}")
    for word in data["brand"] + competitor_patterns(data):
        if "'" in word or "\\" in word or not word.strip():
            raise ValueError(f"{RULES_PATH.name}: bad pattern {word!r} (no quotes or backslashes)")
    for asin in data["own_asins"]:
        if not re.fullmatch(r"[A-Z0-9]{10}", asin):
            raise ValueError(f"{RULES_PATH.name}: bad ASIN {asin!r}")
    return data


def competitor_patterns(data: dict | None = None) -> list[str]:
    """Every competitor pattern, in rule order."""
    data = data or rules()
    return [w for words in data["competitor"].values() for w in words]


def _words_regex(words: list[str]) -> str:
    # Whole words without \b: start or a non-letter, then the word, then a
    # non-letter or end.
    return "(^|[^a-z0-9])(" + "|".join(words) + ")([^a-z0-9]|$)"


def classify(term: str | None) -> str:
    r = rules()
    t = (term or "").strip().lower()
    if not t:
        return "no_search_term"
    if re.search(ASIN_PATTERN, t):
        return "own_asin" if t.upper() in set(r["own_asins"]) else "other_asin"
    if re.search(_words_regex(r["brand"]), t):
        return "brand"
    if re.search(_words_regex(competitor_patterns(r)), t):
        return "competitor"
    return "non_brand"


def competitor_brand(term: str | None) -> str | None:
    """The competitor's name for a competitor term (first brand whose patterns
    match), else None. Only meaningful when classify(term) == 'competitor':
    a term naming your brand and a competitor is brand, and gets None here too."""
    if classify(term) != "competitor":
        return None
    t = (term or "").strip().lower()
    for name, words in rules()["competitor"].items():
        if re.search(_words_regex(words), t):
            return name
    return None


def own_brand_name() -> str:
    """How your brand is displayed: brand_name in the rules file."""
    return rules().get("brand_name") or "Own brand"


def _plain(text: str) -> str:
    """Accents off (Café -> cafe), dots out (A.B. Co -> ab co), lower case."""
    t = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode()
    return re.sub(r"\s+", " ", t.replace(".", "")).strip().lower()


def brand_group(brand: str | None) -> tuple[str | None, str]:
    """A catalog brand name -> (display name, kind), kind 'own' | 'competitor'
    | 'other' | 'unknown'. Your own brand reads as brand_name however the
    catalog spells it; a competitor reads as its name in
    search_term_classes.json (every spelling the patterns match -> one name);
    anything else keeps the catalog's spelling."""
    if not brand or not brand.strip():
        return None, "unknown"
    t = _plain(brand)
    kind = classify(t)
    if kind == "brand":
        return own_brand_name(), "own"
    if kind == "competitor":
        return competitor_brand(t), "competitor"
    return brand.strip(), "other"


def sql_case(column: str) -> str:
    """The same rules as an AMC SQL CASE expression over `column`."""
    r = rules()
    t = f"LOWER(TRIM({column}))"
    own = ", ".join(f"'{a.lower()}'" for a in r["own_asins"]) or "''"
    return (
        f"CASE WHEN {column} IS NULL OR TRIM({column}) = '' THEN 'no_search_term' "
        f"WHEN {t} RLIKE '{ASIN_PATTERN}' AND {t} IN ({own}) THEN 'own_asin' "
        f"WHEN {t} RLIKE '{ASIN_PATTERN}' THEN 'other_asin' "
        f"WHEN {t} RLIKE '{_words_regex(r['brand'])}' THEN 'brand' "
        f"WHEN {t} RLIKE '{_words_regex(competitor_patterns(r))}' THEN 'competitor' "
        f"ELSE 'non_brand' END"
    )


def sql_competitor_case(column: str) -> str:
    """AMC SQL CASE giving the competitor's name, NULL unless the term's class
    is competitor (same order of checks as classify)."""
    r = rules()
    t = f"LOWER(TRIM({column}))"
    whens = " ".join(f"WHEN {t} RLIKE '{_words_regex(words)}' THEN '{name}'"
                     for name, words in r["competitor"].items())
    return (f"CASE WHEN ({sql_case(column)}) <> 'competitor' THEN NULL "
            f"{whens} ELSE NULL END")


def expand_macros(sql: str) -> str:
    """Replace {{term_class(col)}} and {{competitor_brand(col)}} in a query
    file with their CASE expressions."""
    sql = _MACRO.sub(lambda m: sql_case(m.group(1)), sql)
    return _BRAND_MACRO.sub(lambda m: sql_competitor_case(m.group(1)), sql)


def refresh_own_asins(db_path: str) -> int:
    """Rewrite own_asins from the ASINs your Sponsored Products ads advertise
    (amazon_ad_products, amazon_ads_detail_sync.py): an advertised ASIN is
    yours. Returns the count. ASINs you never advertised can be added by hand."""
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    asins = sorted({a.upper() for (a,) in conn.execute(
        "SELECT DISTINCT asin FROM amazon_ad_products WHERE asin IS NOT NULL")
        if re.fullmatch(r"[A-Za-z0-9]{10}", a)})
    conn.close()
    data = json.loads(RULES_PATH.read_text(encoding="utf-8"))
    data["own_asins"] = asins
    RULES_PATH.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    rules.cache_clear()
    return len(asins)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Classify search terms (brand/competitor/non_brand).")
    p.add_argument("terms", nargs="*")
    p.add_argument("--refresh-asins", action="store_true",
                   help="rewrite own_asins in search_term_classes.json from amazon_ad_products")
    args = p.parse_args(argv)
    if args.refresh_asins:
        from warehouse import db as warehouse_db
        print(f"own_asins: {refresh_own_asins(str(warehouse_db.DB_PATH))}")
    for t in args.terms:
        print(f"{classify(t):15} {competitor_brand(t) or '':22} {t}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
