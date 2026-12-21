"""
GA4 tracking audit: is GA4 measuring purchases and traffic correctly?

READ-ONLY. Opens warehouse.db read-only, calls the GA4 Data API and the Shopify
Admin GraphQL API with reads only, and writes nothing to the warehouse or to any
platform. The only file it writes is its own markdown report.

Shopify is ground truth for orders, so GA4 is judged against it:

  1. MONTHLY CAPTURE (warehouse only): GA4 purchases / Shopify online orders
     and GA4 revenue / Shopify line sales, per month. Online orders = source
     'web' or 'checkout_next' (Shopify's newer checkout tags orders
     checkout_next; counting only 'web' makes pre-Aug-2024 capture look like
     2,900%). Sources in SHOPIFY_EXCLUDE_SOURCES (comma-separated, e.g. the
     source id of orders migrated from an old platform) are excluded.
  2. WEEKLY CAPTURE (warehouse only): the same ratio by ISO week for the last
     N weeks — a broken tag shows within a week, not at month end.
  3. TRANSACTION MATCH (API): every GA4 transactionId in the chosen months
     joined to its Shopify order — match rate, ids counted more than once, and
     which Shopify money field the GA4 value equals to the cent (total, total
     minus tax, subtotal, total minus shipping). This is what dates a change in
     the tag's value definition (e.g. a tag change that switched the purchase
     value from the order total to the subtotal).
  4. CHANNEL / ENGAGEMENT DRIFT (warehouse only): sessions by default channel
     group per month; flags a channel whose sessions jump by `--jump` x with no
     matching purchase lift, and engagement-rate drops of `--engagement-drop`
     points or more.

Healthy capture is typically 0.80-0.92 of Shopify online orders (consent
declines and blockers); set your own band with --capture-low / --capture-high.
Keep a dated log of the incidents you find. Never "correct" GA4 numbers in the
warehouse: ga_* mirrors GA4.

USAGE
    python ga4_tracking_audit.py                         # last full month
    python ga4_tracking_audit.py --months 2024-07,2024-08,2026-11
    python ga4_tracking_audit.py --since 2023-01                 # monthly capture history start
    python ga4_tracking_audit.py --no-api                # warehouse checks only
    python ga4_tracking_audit.py --out reports/ga4_audit/custom.md
Always exits 0: it is a report, not a health check.
"""
from __future__ import annotations

import argparse
import os
import re
import sqlite3
import statistics
import sys
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

ONLINE_SOURCES = ("web", "checkout_next")
# Order sources to leave out of "online", e.g. migrated imports with placeholder dates.
EXCLUDE_SOURCES = tuple(s.strip() for s in
                        (os.environ.get("SHOPIFY_EXCLUDE_SOURCES") or "").split(",") if s.strip())
VALUE_FIELDS = ("total", "total_minus_tax", "subtotal", "total_minus_shipping")


# ---- pure logic (tested) ------------------------------------------------------

def ratio(num, den) -> float | None:
    return None if not den else num / den


def flag_ratio(value: float | None, lo: float, hi: float) -> str:
    """'' when inside [lo, hi]; otherwise a short label."""
    if value is None:
        return "no data"
    if value < lo:
        return "LOW"
    if value > hi:
        return "HIGH"
    return ""


def month_bounds(ym: str) -> tuple[str, str]:
    """'2024-02' -> ('2024-02-01', '2024-02-29')."""
    y, m = int(ym[:4]), int(ym[5:7])
    first = date(y, m, 1)
    nxt = date(y + (m == 12), m % 12 + 1, 1)
    return first.isoformat(), (nxt - timedelta(days=1)).isoformat()


def last_full_month(today: date) -> str:
    first = today.replace(day=1)
    return (first - timedelta(days=1)).strftime("%Y-%m")


def value_candidates(order: dict) -> dict[str, float]:
    """Shopify money fields a GA4 purchase value could have been built from."""
    return {
        "total": order["total"],
        "total_minus_tax": order["total"] - order["tax"],
        "subtotal": order["subtotal"],
        "total_minus_shipping": order["total"] - order["shipping"],
    }


def classify_value(ga_value: float, order: dict, tol: float = 0.015) -> list[str]:
    """Names of the Shopify fields the GA4 value equals to the cent."""
    return [k for k, v in value_candidates(order).items() if abs(ga_value - v) <= tol]


def summarize_values(pairs: list[tuple[float, dict]]) -> dict[str, dict]:
    """pairs = (GA4 value per purchase, Shopify order money). Per field: exact
    matches and the median GA4/field ratio."""
    out = {}
    for f in VALUE_FIELDS:
        exact, ratios = 0, []
        for v, o in pairs:
            ref = value_candidates(o)[f]
            if ref:
                ratios.append(v / ref)
            exact += f in classify_value(v, o)
        out[f] = {"exact": exact, "median_ratio": statistics.median(ratios) if ratios else None}
    return out


def dominant_definition(summary: dict[str, dict], n: int) -> str:
    """The field most GA4 values equal exactly; 'unclear' under half of n."""
    best = max(VALUE_FIELDS, key=lambda f: summary[f]["exact"])
    return best if n and summary[best]["exact"] >= n / 2 else "unclear"


def count_duplicates(rows: list[tuple[str, float]]) -> tuple[int, int, int]:
    """rows = (transactionId, purchases). Returns (ids, ids counted >1 time,
    purchases with no transaction id)."""
    ids = dups = no_id = 0
    for tid, p in rows:
        if tid in ("", "(not set)"):
            no_id += int(p)
            continue
        ids += 1
        dups += p > 1
    return ids, dups, no_id


def normalize_name(name: str | None) -> str:
    return (name or "").strip().lstrip("#")


def match_transaction(tid: str, by_name: dict[str, str], ids: set[str]) -> str | None:
    """GA4 transactionId -> Shopify numeric order id. A tag may send the order
    NAME (#1001) or the numeric order id, and the style can change over time:
    both are tried."""
    t = tid.strip()
    if t in ids:
        return t
    hit = by_name.get(normalize_name(t))
    if hit:
        return hit
    m = re.search(r"(\d{9,})", t)
    return m.group(1) if m and m.group(1) in ids else None


def channel_jumps(sessions: dict[str, dict[str, float]], purchases: dict[str, dict[str, float]],
                  months: list[str], factor: float = 2.0, min_sessions: float = 2000) -> list[str]:
    """Flag a channel whose sessions grew >= factor month over month while its
    purchases grew by less than half that — traffic the business didn't feel."""
    out = []
    for ch, by_m in sessions.items():
        for prev, cur in zip(months, months[1:]):
            s0, s1 = by_m.get(prev, 0), by_m.get(cur, 0)
            if s1 < min_sessions or s0 <= 0 or s1 / s0 < factor:
                continue
            p0, p1 = purchases.get(ch, {}).get(prev, 0), purchases.get(ch, {}).get(cur, 0)
            plift = (p1 / p0) if p0 else (float("inf") if p1 else 1.0)
            if plift < 1 + (factor - 1) / 2:
                out.append(f"{cur}: {ch} sessions {s0:,.0f} -> {s1:,.0f} (x{s1 / s0:.1f}), "
                           f"purchases {p0:,.0f} -> {p1:,.0f}")
    return sorted(out)


def engagement_drops(rates: dict[str, float], months: list[str], points: float = 15) -> list[str]:
    """Month-over-month engagement-rate drops of `points` percentage points+."""
    out = []
    for prev, cur in zip(months, months[1:]):
        if prev in rates and cur in rates and rates[prev] - rates[cur] >= points:
            out.append(f"{cur}: engagement {rates[prev]:.1f}% -> {rates[cur]:.1f}%")
    return out


# ---- warehouse reads -------------------------------------------------------------

def _connect_ro():
    from warehouse import db
    return db.connect_readonly()          # mode=ro: this script never writes


def _online_filter(alias: str = "o", exclude: tuple[str, ...] | None = None) -> str:
    """SQL for Shopify online orders. Source names are quoted, never trusted."""
    q = lambda v: "'" + str(v).replace("'", "''") + "'"
    srcs = ",".join(q(s) for s in ONLINE_SOURCES)
    sql = f"{alias}.platform='shopify' AND {alias}.source IN ({srcs})"
    exclude = EXCLUDE_SOURCES if exclude is None else exclude
    if exclude:
        sql += f" AND {alias}.source NOT IN ({','.join(q(s) for s in exclude)})"
    return sql


def default_since(today: date, years: int = 3) -> str:
    """First month of the monthly-capture history: `years` before the last full month."""
    lfm = last_full_month(today)
    return f"{int(lfm[:4]) - years}{lfm[4:]}"


def monthly_capture(conn, start: str, end: str) -> list[dict]:
    shop = {m: (n, s) for m, n, s in conn.execute(f"""
        SELECT substr(o.order_date,1,7), COUNT(DISTINCT o.order_id), SUM(o.total)
        FROM orders o WHERE {_online_filter()} AND o.order_date BETWEEN ? AND ?
        GROUP BY 1""", (start, end))}
    ga = {m: (p, r, s) for m, p, r, s in conn.execute("""
        SELECT substr(date,1,7), SUM(purchases), SUM(revenue), SUM(sessions)
        FROM ga_metrics WHERE date BETWEEN ? AND ? GROUP BY 1""", (start, end))}
    rows = []
    for m in sorted(set(shop) | set(ga)):
        n, s = shop.get(m, (0, 0.0))
        p, r, sess = ga.get(m, (0, 0.0, 0))
        rows.append({"month": m, "orders": n, "shop_sales": s or 0.0, "ga_purchases": p or 0,
                     "ga_revenue": r or 0.0, "ga_sessions": sess or 0,
                     "capture": ratio(p or 0, n), "value": ratio(r or 0, s)})
    return rows


def weekly_capture(conn, weeks: int, today: date) -> list[dict]:
    end = today - timedelta(days=today.isoweekday())          # last Sunday
    start = end - timedelta(days=7 * weeks - 1)
    shop = dict(conn.execute(f"""
        SELECT o.order_date, COUNT(DISTINCT o.order_id) FROM orders o
        WHERE {_online_filter()} AND o.order_date BETWEEN ? AND ? GROUP BY 1""",
                             (start.isoformat(), end.isoformat())))
    ga = dict(conn.execute("""SELECT date, SUM(purchases) FROM ga_metrics
                              WHERE date BETWEEN ? AND ? GROUP BY 1""",
                           (start.isoformat(), end.isoformat())))
    agg: dict[str, list] = defaultdict(lambda: [0, 0])
    d = start
    while d <= end:
        wk = d.strftime("%G-W%V")
        agg[wk][0] += ga.get(d.isoformat(), 0) or 0
        agg[wk][1] += shop.get(d.isoformat(), 0) or 0
        d += timedelta(days=1)
    return [{"week": w, "ga_purchases": p, "orders": n, "capture": ratio(p, n)}
            for w, (p, n) in sorted(agg.items())]


def channel_series(conn, months: list[str]):
    sessions: dict[str, dict[str, float]] = defaultdict(dict)
    purchases: dict[str, dict[str, float]] = defaultdict(dict)
    eng_num: dict[str, float] = defaultdict(float)
    eng_den: dict[str, float] = defaultdict(float)
    if not months:                     # no GA4 or Shopify rows yet
        return sessions, purchases, {}
    for m, ch, s, e, p in conn.execute(
            "SELECT substr(date,1,7), channel, SUM(sessions), SUM(engaged_sessions), SUM(purchases) "
            "FROM ga_metrics WHERE substr(date,1,7) BETWEEN ? AND ? GROUP BY 1, 2",
            (months[0], months[-1])):
        sessions[ch][m] = s or 0
        purchases[ch][m] = p or 0
        eng_num[m] += e or 0
        eng_den[m] += s or 0
    rates = {m: 100 * eng_num[m] / eng_den[m] for m in eng_den if eng_den[m]}
    return sessions, purchases, rates


# ---- API reads -----------------------------------------------------------------

def _ga_client():
    from google.analytics.data_v1beta import BetaAnalyticsDataClient
    from google.oauth2 import service_account
    cred = os.environ.get("GA4_CREDENTIALS_FILE", "").strip().strip('"')
    creds = service_account.Credentials.from_service_account_file(
        cred, scopes=["https://www.googleapis.com/auth/analytics.readonly"])
    return BetaAnalyticsDataClient(credentials=creds)


def ga_transactions(client, start: str, end: str) -> list[tuple[str, float, float]]:
    """(transactionId, purchases, purchaseRevenue) for the window."""
    from google.analytics.data_v1beta.types import DateRange, Dimension, Metric, RunReportRequest
    out, offset = [], 0
    while True:
        r = client.run_report(RunReportRequest(
            property=f"properties/{os.environ['GA4_PROPERTY_ID'].strip()}",
            dimensions=[Dimension(name="transactionId")],
            metrics=[Metric(name="ecommercePurchases"), Metric(name="purchaseRevenue")],
            date_ranges=[DateRange(start_date=start, end_date=end)], limit=100000, offset=offset))
        out += [(x.dimension_values[0].value, float(x.metric_values[0].value),
                 float(x.metric_values[1].value)) for x in r.rows]
        offset += len(r.rows)
        if not r.rows or offset >= r.row_count:
            return out


def shopify_order_money(ids: list[str]) -> dict[str, dict]:
    """Numeric order id -> total / subtotal / shipping / tax, read-only."""
    import requests
    from warehouse.connectors import shopify
    shop = os.environ["SHOPIFY_SHOP"].strip()
    url = f"https://{shop}/admin/api/{shopify.API_VERSION}/graphql.json"
    q = """query($ids:[ID!]!){nodes(ids:$ids){... on Order{legacyResourceId
      totalPriceSet{shopMoney{amount}} subtotalPriceSet{shopMoney{amount}}
      totalShippingPriceSet{shopMoney{amount}} totalTaxSet{shopMoney{amount}}}}}"""
    out = {}
    for i in range(0, len(ids), 50):
        r = requests.post(url, timeout=90,
                          headers={"X-Shopify-Access-Token": shopify._access_token(shop)},
                          json={"query": q, "variables": {"ids": [f"gid://shopify/Order/{x}" for x in ids[i:i + 50]]}})
        r.raise_for_status()
        for n in (r.json().get("data") or {}).get("nodes") or []:
            if n:
                m = lambda k: float(n[k]["shopMoney"]["amount"])
                out[str(n["legacyResourceId"])] = {
                    "total": m("totalPriceSet"), "subtotal": m("subtotalPriceSet"),
                    "shipping": m("totalShippingPriceSet"), "tax": m("totalTaxSet")}
    return out


def transaction_check(conn, client, ym: str, sample: int) -> dict:
    start, end = month_bounds(ym)
    tx = ga_transactions(client, start, end)
    ids_n, dups, no_id = count_duplicates([(t, p) for t, p, _ in tx])
    # Order names can repeat across years (imports, store resets), so map within a padded window.
    lo = (date.fromisoformat(start) - timedelta(days=2)).isoformat()
    hi = (date.fromisoformat(end) + timedelta(days=2)).isoformat()
    by_name, ids = {}, set()
    for oid, name in conn.execute(
            "SELECT DISTINCT order_id, order_name FROM orders WHERE platform='shopify' "
            "AND order_date BETWEEN ? AND ?", (lo, hi)):
        ids.add(str(oid))
        by_name.setdefault(normalize_name(name), str(oid))
    matched = [(t, p, r, match_transaction(t, by_name, ids)) for t, p, r in tx
               if t not in ("", "(not set)")]
    hit = [x for x in matched if x[3]]
    style = "numeric order id" if sum(len(t) >= 12 for t, *_ in hit) > len(hit) / 2 else "order name"
    samp = hit[:sample]
    money = shopify_order_money([x[3] for x in samp]) if samp else {}
    pairs = [(r / p, money[oid]) for t, p, r, oid in samp if p and oid in money]
    summary = summarize_values(pairs)
    return {"month": ym, "ids": ids_n, "dups": dups, "no_id": no_id, "matched": len(hit),
            "id_style": style, "sampled": len(pairs), "values": summary,
            "definition": dominant_definition(summary, len(pairs))}


# ---- report ----------------------------------------------------------------------

def _f(x, digits=2):
    return "—" if x is None else f"{x:.{digits}f}"


def render(today: date, monthly, weekly, txn, jumps, drops, rates, months, cfg) -> str:
    since = getattr(cfg, "since", None) or "the start"
    L = [f"# GA4 tracking audit — {today.isoformat()}", "",
         f"Healthy capture band: {cfg.cap_lo:.2f}–{cfg.cap_hi:.2f} of Shopify online orders. "
         "Keep a dated log of the incidents this report finds.", ""]
    L += ["## 1. Monthly capture (last 24 months)", "",
          "| Month | Shopify online orders | GA4 purchases | Capture | GA4 revenue / Shopify line sales | Flag |",
          "|---|---:|---:|---:|---:|---|"]
    for r in monthly[-24:]:
        flag = flag_ratio(r["capture"], cfg.cap_lo, cfg.cap_hi)
        L.append(f"| {r['month']} | {r['orders']:,} | {r['ga_purchases']:,.0f} | {_f(r['capture'])} | "
                 f"{_f(r['value'])} | {flag} |")
    L += ["", "Revenue ratio is context only: GA4's value definition changed (see section 3), and "
          "Shopify line sales exclude shipping and tax.", ""]
    L += [f"## 2. Weekly capture (last {len(weekly)} weeks)", "",
          "| ISO week | Shopify online orders | GA4 purchases | Capture | Flag |", "|---|---:|---:|---:|---|"]
    for w in weekly:
        L.append(f"| {w['week']} | {w['orders']:,} | {w['ga_purchases']:,.0f} | {_f(w['capture'])} | "
                 f"{flag_ratio(w['capture'], cfg.cap_lo, cfg.cap_hi)} |")
    L.append("")
    L += ["## 3. Transaction match (GA4 transactionId → Shopify order)", ""]
    if txn is None:
        L += ["Skipped (`--no-api`).", ""]
    else:
        for t in txn:
            L += [f"### {t['month']}",
                  f"- {t['ids']:,} transaction ids; matched to a Shopify order: **{t['matched']:,}** "
                  f"({_f(ratio(t['matched'], t['ids']) and 100 * ratio(t['matched'], t['ids']), 1)}%). "
                  f"Id style: {t['id_style']}.",
                  f"- Ids counted more than once: **{t['dups']}**; purchases with no transaction id: {t['no_id']}.",
                  f"- GA4 value definition (sample {t['sampled']}): **{t['definition']}**", "",
                  "| Shopify field | Exact to the cent | Median GA4 / field |", "|---|---:|---:|"]
            for f in VALUE_FIELDS:
                v = t["values"][f]
                L.append(f"| {f} | {v['exact']} | {_f(v['median_ratio'], 3)} |")
            L.append("")
    L += ["## 4. Channel and engagement drift (last 12 months)", ""]
    L += ["Engagement rate by month: " + ", ".join(f"{m} {rates[m]:.0f}%" for m in months if m in rates), ""]
    L += ["**Channel jumps without a purchase lift:**"] + ([f"- {j}" for j in jumps] or ["- none"]) + [""]
    L += [f"**Engagement drops of {cfg.engagement_drop:.0f}+ points:**"] + \
         ([f"- {d}" for d in drops] or ["- none"]) + [""]
    flagged = [f"{r['month']} ({_f(r['capture'])})" for r in monthly
               if flag_ratio(r["capture"], cfg.cap_lo, cfg.cap_hi)]
    L += ["## Summary", "",
          f"- Months outside the capture band (all history since {since}): {', '.join(flagged) or 'none'}.",
          f"- Weeks outside the band: {', '.join(w['week'] for w in weekly if flag_ratio(w['capture'], cfg.cap_lo, cfg.cap_hi)) or 'none'}.",
          f"- Channel jumps: {len(jumps)}; engagement drops: {len(drops)}.",
          "- Record new, unexplained findings in your incident log, dated.", ""]
    return "\n".join(L)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Read-only GA4 tracking audit against Shopify.")
    ap.add_argument("--months", help="comma list of YYYY-MM for the transaction match "
                                     "(default: last full month)")
    ap.add_argument("--since", help="YYYY-MM: first month of the monthly capture history "
                                    "(default: three years before the last full month)")
    ap.add_argument("--weeks", type=int, default=12)
    ap.add_argument("--sample", type=int, default=150, help="orders per month for the value check")
    ap.add_argument("--capture-low", dest="cap_lo", type=float, default=0.80)
    ap.add_argument("--capture-high", dest="cap_hi", type=float, default=0.92)
    ap.add_argument("--jump", type=float, default=2.0, help="session growth factor to flag")
    ap.add_argument("--engagement-drop", dest="engagement_drop", type=float, default=15.0)
    ap.add_argument("--no-api", action="store_true", help="warehouse checks only")
    ap.add_argument("--out", help="report path (default reports/ga4_audit/<date>.md)")
    cfg = ap.parse_args(argv)

    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env")
    today = date.today()
    conn = _connect_ro()
    lfm = last_full_month(today)
    cfg.since = cfg.since or default_since(today)
    monthly = monthly_capture(conn, month_bounds(cfg.since)[0], month_bounds(lfm)[1])
    weekly = weekly_capture(conn, cfg.weeks, today)
    months = sorted({r["month"] for r in monthly})[-12:]
    sessions, purchases, rates = channel_series(conn, months)
    jumps = channel_jumps(sessions, purchases, months, cfg.jump)
    drops = engagement_drops(rates, months, cfg.engagement_drop)
    txn = None
    if not cfg.no_api:
        client = _ga_client()
        wanted = [m.strip() for m in (cfg.months or lfm).split(",") if m.strip()]
        txn = [transaction_check(conn, client, m, cfg.sample) for m in wanted]
    conn.close()

    report = render(today, monthly, weekly, txn, jumps, drops, rates, months, cfg)
    out = Path(cfg.out) if cfg.out else ROOT / "reports" / "ga4_audit" / f"{today.isoformat()}.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(report, encoding="utf-8")
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass
    print(report)
    print(f"\nReport written to {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
