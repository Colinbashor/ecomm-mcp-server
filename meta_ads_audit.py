"""Read-only Meta Ads audit (skill: .claude/skills/meta-ads-audit).

Checks the things that silently corrupt every downstream number:

  1. TRACKING PARAMETERS on every ACTIVE ad: malformed {{...}} placeholders
     (Meta substitutes only well-formed, known macros and sends anything else
     as literal text), missing utm_source / utm_medium / utm_campaign, a
     utm_source GA4's default channel rules won't call social (so the traffic
     lands in "Paid Other"), a medium GA4 won't call paid, any extra
     parameters you require (META_REQUIRED_URL_PARAMS, e.g. an attribution
     tool's ad-id parameter), and how many ads share each template.
  2. SPEND RECONCILIATION (only when the warehouse also holds Triple Whale
     tables, which this repo does not create): ad_metrics (Meta API) vs
     tw_ads_daily (facebook-ads), by day for 30 days and by month for 12.
  3. HYGIENE: active campaign / ad set / ad counts, active ads that spent
     nothing in 7 days, learning-limited ad sets, spend concentration.
  4. DELIVERY + ATTRIBUTION: campaigns still ACTIVE after
     their stop_time (an ended promo can leave the account nearly dark), ad
     sets that include a custom audience with Advantage+ audience ON (Meta may
     deliver past the list), the 1-day view-through share of Meta's purchase
     value with a 7-day-click-only ROAS, and (with Triple Whale tables)
     Meta-reported revenue vs Triple Whale's models for the same 30 days.

READ-ONLY by construction: GET requests only, the read-only system-user token
(ads_read + read_insights), and the warehouse opened mode=ro. It never changes
an ad; fixes are made in Ads Manager by whoever runs the Meta account.

    python meta_ads_audit.py                      # full audit -> stdout + reports/meta_audit/<date>.md
    python meta_ads_audit.py --no-api             # warehouse-only checks (concentration, reconciliation)
    python meta_ads_audit.py --out C:\\path\\x.md

Always exits 0: this is a report, not a health check.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections import Counter
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

ROOT = Path(__file__).resolve().parent

# Meta's documented dynamic URL parameters ("Add URL parameters to your ads").
# Anything else inside {{ }} is sent as literal text.
META_MACROS = frozenset({
    "campaign.id", "campaign.name", "adset.id", "adset.name",
    "ad.id", "ad.name", "placement", "site_source_name",
})

# Sources GA4's default channel group treats as social (a subset of Google's
# published "social sites" list, covering every Meta property plus common
# shorthands). GA4 calls a session Paid Social when the source is on that list
# AND the medium matches GA4_PAID_MEDIUM. A combined source such as "FBIG" is NOT
# on it, so that traffic lands in Paid Other. Extend from Google's list if needed.
GA4_SOCIAL_SOURCES = frozenset({
    "facebook", "fb", "facebook.com", "m.facebook.com", "l.facebook.com",
    "lm.facebook.com", "web.facebook.com", "instagram", "ig", "instagram.com",
    "l.instagram.com", "messenger", "messenger.com", "threads", "threads.net",
    "meta", "whatsapp", "audience network", "an",
})
GA4_PAID_MEDIUM = re.compile(r"^(.*cp.*|ppc|retargeting|paid.*)$", re.I)

REQUIRED_UTMS = ("utm_source", "utm_medium", "utm_campaign")
# Extra parameters every ad must carry, comma-separated (e.g. an attribution
# tool's "tw_source,tw_adid"). Empty: only the utm_* above are required.
REQUIRED_EXTRA_PARAMS = tuple(p.strip() for p in
                              (os.environ.get("META_REQUIRED_URL_PARAMS") or "").split(",") if p.strip())
_WELL_FORMED = re.compile(r"\{\{([^{}]*)\}\}")


# ---------------------------------------------------------------- pure checks

def split_params(url_tags: str) -> list[tuple[str, str]]:
    """'a=1&b={{x}}' -> [('a','1'), ('b','{{x}}')], keeping order and raw text
    (no URL-decoding: the template is what we audit)."""
    out = []
    for part in (url_tags or "").strip().lstrip("?&").split("&"):
        if not part:
            continue
        k, _, v = part.partition("=")
        out.append((k.strip(), v.strip()))
    return out


def placeholder_problems(value: str) -> list[str]:
    """Problems with the {{...}} placeholders in one parameter value."""
    problems = []
    for name in _WELL_FORMED.findall(value):
        if name.strip() not in META_MACROS:
            problems.append(f"unknown macro {{{{{name}}}}} (sent as literal text)")
    leftover = _WELL_FORMED.sub("", value)
    if "{" in leftover or "}" in leftover:
        problems.append(f"malformed placeholder in {value!r} (unbalanced braces: "
                        "Meta will not substitute it)")
    return problems


def ga4_classifies_as_paid_social(source: str | None, medium: str | None) -> bool:
    return bool(source and medium and source.strip().lower() in GA4_SOCIAL_SOURCES
                and GA4_PAID_MEDIUM.match(medium.strip()))


def audit_template(url_tags: str, required_extra: tuple[str, ...] = ()) -> list[str]:
    """Every finding for one ad's URL-parameter template ([] = clean)."""
    params = split_params(url_tags)
    if not params:
        return ["no URL parameters: GA4 sees this traffic as facebook / referral or "
                "Direct, and attribution tools get no ad id"]
    d = {k: v for k, v in params}
    findings = []
    for k, v in params:
        findings += [f"{k}: {p}" for p in placeholder_problems(v)]
    for k in REQUIRED_UTMS:
        if not d.get(k):
            findings.append(f"missing {k}")
    src, med = d.get("utm_source"), d.get("utm_medium")
    if src and src.strip().lower() not in GA4_SOCIAL_SOURCES:
        findings.append(f"utm_source={src} is not a GA4 social source: sessions land in "
                        "Paid Other, not Paid Social (use utm_source=facebook)")
    if med and not GA4_PAID_MEDIUM.match(med.strip()):
        findings.append(f"utm_medium={med} doesn't match GA4's paid rule "
                        "(^(.*cp.*|ppc|retargeting|paid.*)$)")
    for k in required_extra:
        if k not in d:
            findings.append(f"missing required parameter {k}")
    return findings


def tags_from_creative(creative: dict | None) -> str:
    """url_tags, else the query string of the first link in the creative."""
    creative = creative or {}
    if creative.get("url_tags"):
        return creative["url_tags"]
    blob = json.dumps({k: creative.get(k) for k in ("object_story_spec", "asset_feed_spec")})
    m = re.search(r'https?://[^"\s]+\?([^"\s]+)', blob)
    return m.group(1) if m else ""


def reconcile(ours: dict[str, float], theirs: dict[str, float], *, today: date,
              settle_days: int = 3, tolerance: float = 0.01) -> list[dict]:
    """Day/month keyed spend comparison. A key is flagged when both sides are
    settled (older than settle_days, for day keys) and differ by > tolerance."""
    rows = []
    for k in sorted(set(ours) | set(theirs)):
        a, b = round(ours.get(k, 0.0), 2), round(theirs.get(k, 0.0), 2)
        diff = round(a - b, 2)
        rel = abs(diff) / max(abs(a), abs(b)) if max(abs(a), abs(b)) else 0.0
        settled = True
        if len(k) == 10:   # a day key
            settled = date.fromisoformat(k) <= today - timedelta(days=settle_days)
        rows.append({"key": k, "meta_api": a, "triple_whale": b, "diff": diff,
                     "rel": rel, "settled": settled, "flag": settled and rel > tolerance})
    return rows


def concentration(spend_by_campaign: dict[str, float], top: int = 5) -> float:
    total = sum(spend_by_campaign.values())
    if not total:
        return 0.0
    return sum(sorted(spend_by_campaign.values(), reverse=True)[:top]) / total


# ------------------------------------------- delivery + attribution (pure)

PURCHASE_TYPES = ("omni_purchase", "purchase", "offsite_conversion.fb_pixel_purchase")


def purchase_action(rows: list[dict] | None) -> dict:
    """The ONE canonical purchase entry of an actions/action_values list
    (omni_purchase, else purchase, else the pixel type). Summing every
    *purchase* type double-counts (see docs/meta-ads.md)."""
    by_type = {r.get("action_type"): r for r in rows or []}
    for t in PURCHASE_TYPES:
        if t in by_type:
            return by_type[t]
    return {}


def view_through_split(insight_row: dict) -> dict:
    """Spend, total / 7d-click / 1d-view purchase value, the view share and
    both ROAS figures, from one insights row pulled with
    action_attribution_windows ["7d_click","1d_view"]. 1d_view credits anyone
    who saw the ad without clicking and bought within a day: on retargeting
    and promo sets that is mostly people who would have bought anyway."""
    v = purchase_action(insight_row.get("action_values"))

    def num(k: str) -> float:
        return float(v.get(k) or 0)

    spend = float(insight_row.get("spend") or 0)
    total, click, view = num("value"), num("7d_click"), num("1d_view")
    return {"spend": spend, "value": total, "click_value": click, "view_value": view,
            "view_share": view / total if total else 0.0,
            "roas": total / spend if spend else 0.0,
            "click_roas": click / spend if spend else 0.0}


def ended_but_active(campaigns: list[dict], now_iso: str) -> list[dict]:
    """ACTIVE campaigns whose stop_time has passed: Ads Manager still lists
    them as active, but nothing delivers. It matters when that campaign carried
    most of the spend (a Black Friday promo can carry most of a week's spend)."""
    from datetime import datetime
    now = datetime.fromisoformat(now_iso)
    out = []
    for c in campaigns:
        stop = c.get("stop_time")
        if c.get("effective_status") == "ACTIVE" and stop:
            if datetime.strptime(stop, "%Y-%m-%dT%H:%M:%S%z") < now:
                out.append(c)
    return out


def advantage_audience_on_lists(adsets: list[dict]) -> list[dict]:
    """Ad sets that INCLUDE a custom audience (retargeting / re-engagement)
    while Advantage+ audience is on: the include list becomes a suggestion, so
    a 'retargeting' set can spend most of its budget on new people (one
    re-engagement set put about two thirds of its 30-day spend in Meta's
    prospecting segment)."""
    out = []
    for s in adsets:
        t = s.get("targeting") or {}
        inc = list(t.get("custom_audiences") or [])
        for fs in t.get("flexible_spec") or []:
            inc += fs.get("custom_audiences") or []
        if inc and (t.get("targeting_automation") or {}).get("advantage_audience") == 1:
            out.append({"id": s.get("id"), "name": s.get("name"),
                        "includes": [a.get("name", a.get("id")) for a in inc]})
    return out


def attribution_ratio(meta_revenue: float, tw_revenue: float) -> float | None:
    """Triple Whale attributed revenue as a share of Meta-reported revenue
    (None when Meta reported nothing). Neither is 'right', but a wide gap means
    Meta's own ROAS should not drive budget on its own."""
    return tw_revenue / meta_revenue if meta_revenue else None


# ---------------------------------------------------------------- I/O (main)

def _graph_get_all(path: str, params: dict) -> list[dict]:
    from warehouse import net
    from warehouse.connectors.meta_ads import API_VERSION
    url = f"https://graph.facebook.com/{API_VERSION}/{path}"
    params = {**params, "access_token": os.environ["META_ACCESS_TOKEN"].strip()}
    out = []
    while url:
        resp = net.request("GET", url, params=params, timeout=120)
        body = resp.json()
        if resp.status_code != 200:
            raise RuntimeError(f"GET {path}: {resp.status_code} "
                               f"{(body.get('error') or {}).get('message')}")
        out += body.get("data", [])
        url, params = (body.get("paging") or {}).get("next"), None
    return out


def _has_table(conn, name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type IN ('table','view') AND name=?",
                        (name,)).fetchone() is not None


def _warehouse_spend(conn, today: date) -> tuple[dict, dict, dict, dict, dict]:
    """Triple Whale sides (day_t, mon_t) are empty without tw_ads_daily."""
    has_tw = _has_table(conn, "tw_ads_daily")
    start_d = (today - timedelta(days=30)).isoformat()
    start_m = (today.replace(day=1) - timedelta(days=330)).replace(day=1).isoformat()
    q = lambda s, *a: dict(conn.execute(s, a).fetchall())
    tq = q if has_tw else (lambda s, *a: {})
    day_m = q("SELECT date, SUM(spend) FROM ad_metrics WHERE platform='meta' AND date >= ? "
              "AND date < ? GROUP BY 1", start_d, today.isoformat())
    day_t = tq("SELECT date, SUM(spend) FROM tw_ads_daily WHERE channel='facebook-ads' "
              "AND date >= ? AND date < ? GROUP BY 1", start_d, today.isoformat())
    mon_m = q("SELECT substr(date,1,7), SUM(spend) FROM ad_metrics WHERE platform='meta' "
              "AND date >= ? AND date < ? GROUP BY 1", start_m, today.replace(day=1).isoformat())
    mon_t = tq("SELECT substr(date,1,7), SUM(spend) FROM tw_ads_daily WHERE channel='facebook-ads' "
              "AND date >= ? AND date < ? GROUP BY 1", start_m, today.replace(day=1).isoformat())
    camp = q("SELECT COALESCE(campaign_name, campaign_id), SUM(spend) FROM ad_metrics "
             "WHERE platform='meta' AND date >= ? GROUP BY 1", start_d)
    return day_m, day_t, mon_m, mon_t, camp


def _warehouse_attribution(conn, today: date, days: int = 30) -> tuple[float, float, dict]:
    """(Meta spend, Meta-reported revenue, {TW model: revenue}) over the last
    `days` days before today, Triple Whale's lifetime window ({} without
    tw_attribution_daily)."""
    lo, hi = (today - timedelta(days=days)).isoformat(), today.isoformat()
    spend, rev = conn.execute("SELECT COALESCE(SUM(spend),0), COALESCE(SUM(revenue),0) FROM ad_metrics "
                              "WHERE platform='meta' AND date >= ? AND date < ?", (lo, hi)).fetchone()
    if not _has_table(conn, "tw_attribution_daily"):
        return float(spend), float(rev), {}
    tw = dict(conn.execute("SELECT model, SUM(order_revenue) FROM tw_attribution_daily "
                           "WHERE channel='facebook-ads' AND attribution_window='lifetime' "
                           "AND date >= ? AND date < ? GROUP BY 1", (lo, hi)).fetchall())
    return float(spend), float(rev), tw


def _fmt_recon(title: str, rows: list[dict]) -> list[str]:
    flagged = [r for r in rows if r["flag"]]
    out = [f"### {title}", "",
           f"{len(rows)} periods compared, **{len(flagged)} flagged** (> 1% apart once settled).", ""]
    show = flagged or rows[-7:]
    if show:
        out += ["| period | Meta API | Triple Whale | diff | settled |", "|---|---:|---:|---:|---|"]
        out += [f"| {r['key']} | {r['meta_api']:,.2f} | {r['triple_whale']:,.2f} | "
                f"{r['diff']:+,.2f} | {'yes' if r['settled'] else 'no'} |" for r in show]
        if not flagged:
            out.append("")
            out.append("_(no flags; latest periods shown)_")
    return out + [""]


def main(argv: list[str] | None = None) -> int:
    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env")
    ap = argparse.ArgumentParser(description="Read-only Meta Ads audit.")
    ap.add_argument("--no-api", action="store_true", help="warehouse-only checks")
    ap.add_argument("--out", help="markdown path (default reports/meta_audit/<date>.md)")
    args = ap.parse_args(argv)
    today = date.today()
    lines = [f"# Meta Ads audit — {today.isoformat()}", "",
             f"Account `{os.environ.get('META_AD_ACCOUNT_ID', '?')}` · read-only "
             "(no ad was changed).", ""]

    # --- 1. tracking parameters + 3. hygiene (API)
    if args.no_api:
        lines += ["## Tracking parameters", "", "_skipped (--no-api)_", ""]
    else:
        acct = os.environ["META_AD_ACCOUNT_ID"].strip()
        active = '["ACTIVE"]'
        ads = _graph_get_all(f"{acct}/ads", {
            "fields": "id,name,adset_id,campaign_id,creative{url_tags,object_story_spec,asset_feed_spec}",
            "effective_status": active, "limit": 100})
        templates = Counter(tags_from_creative(a.get("creative")) for a in ads)
        flagged_ads = sum(n for t, n in templates.items() if audit_template(t, REQUIRED_EXTRA_PARAMS))
        lines += ["## Tracking parameters", "",
                  f"**{len(ads)} active ads**, {len(templates)} distinct template(s); "
                  f"**{flagged_ads}** ad(s) on a template with findings.", ""]
        for t, n in templates.most_common():
            findings = audit_template(t, REQUIRED_EXTRA_PARAMS)
            lines += [f"### {n} ad(s): {'clean' if not findings else f'{len(findings)} finding(s)'}",
                      "", f"`{t or '(none)'}`", ""]
            lines += [f"- {f}" for f in findings] + [""]
        lines += ["A template that passes (add your attribution tool's parameters):", "",
                  "`utm_source=facebook&utm_medium=paid-social&utm_campaign={{campaign.name}}"
                  "&utm_term={{adset.name}}&utm_content={{ad.name}}`", ""]

        camps = _graph_get_all(f"{acct}/campaigns", {"fields": "id,name,effective_status,stop_time",
                                                     "effective_status": active, "limit": 500})
        adsets = _graph_get_all(f"{acct}/adsets", {
            "fields": "id,name,learning_stage_info,targeting", "effective_status": active, "limit": 500})
        spend7 = {r.get("ad_id"): float(r.get("spend", 0)) for r in _graph_get_all(
            f"{acct}/insights", {"level": "ad", "date_preset": "last_7d",
                                 "fields": "ad_id,spend", "limit": 500})}
        idle = [a for a in ads if spend7.get(a["id"], 0.0) == 0.0]
        learning = Counter(((s.get("learning_stage_info") or {}).get("status") or "n/a") for s in adsets)
        lines += ["## Hygiene", "",
                  f"- Active: {len(camps)} campaigns · {len(adsets)} ad sets · {len(ads)} ads",
                  f"- Active ads with **$0 spend in the last 7 days**: {len(idle)}"
                  + (f" (e.g. {', '.join(a.get('name', a['id']) for a in idle[:5])})" if idle else ""),
                  "- Ad set learning status: " + ", ".join(f"{k} {v}" for k, v in learning.most_common()),
                  ""]

        from datetime import datetime, timezone
        ended = ended_but_active(camps, datetime.now(timezone.utc).isoformat())
        adv = advantage_audience_on_lists(adsets)
        attr = _graph_get_all(f"{acct}/insights", {
            "level": "campaign", "date_preset": "last_30d", "limit": 500,
            "fields": "campaign_name,spend,action_values",
            "action_attribution_windows": '["7d_click","1d_view"]'})
        splits = sorted(((r.get("campaign_name", "?"), view_through_split(r)) for r in attr),
                        key=lambda kv: -kv[1]["spend"])
        tot = {k: sum(x[k] for _, x in splits) for k in ("spend", "value", "click_value", "view_value")}
        lines += ["## Delivery and attribution", "",
                  f"- Campaigns still ACTIVE after their stop_time: **{len(ended)}**"
                  + (f" ({', '.join(c['name'] for c in ended)})" if ended else ""),
                  "- Ad sets that include a custom audience with **Advantage+ audience ON**: "
                  f"**{len(adv)}**" + (f" ({', '.join(a['name'] for a in adv[:6])})" if adv else ""),
                  "", "### 1-day view-through share of Meta purchase value (last 30 days)", "",
                  f"Account: ${tot['value']:,.0f} reported, ${tot['view_value']:,.0f} of it 1-day view "
                  f"(**{(tot['view_value'] / tot['value'] if tot['value'] else 0):.0%}**). "
                  f"ROAS {tot['value'] / tot['spend'] if tot['spend'] else 0:.2f} as reported, "
                  f"**{tot['click_value'] / tot['spend'] if tot['spend'] else 0:.2f} on 7-day click only**.", "",
                  "| campaign | spend | reported ROAS | 7d-click ROAS | view share |", "|---|---:|---:|---:|---:|"]
        lines += [f"| {n} | {x['spend']:,.0f} | {x['roas']:.2f} | {x['click_roas']:.2f} | {x['view_share']:.0%} |"
                  for n, x in splits] + [""]

    # --- 2. spend reconciliation + concentration (warehouse)
    from warehouse import db
    conn = db.connect_readonly()          # mode=ro: this script never writes
    try:
        day_m, day_t, mon_m, mon_t, camp = _warehouse_spend(conn, today)
        a_spend, a_rev, a_tw = _warehouse_attribution(conn, today)
    finally:
        conn.close()
    if day_t or mon_t:
        lines += ["## Spend: Meta API vs Triple Whale", ""]
        lines += _fmt_recon("Daily, last 30 days", reconcile(day_m, day_t, today=today))
        lines += _fmt_recon("Monthly, last 12 months", reconcile(mon_m, mon_t, today=today))
    share = concentration(camp)
    top = sorted(camp.items(), key=lambda kv: -kv[1])[:5]
    lines += ["## Spend concentration (last 30 days)", "",
              f"Top 5 campaigns = **{share:.0%}** of Meta spend.", ""]
    lines += [f"- {name}: ${s:,.2f}" for name, s in top] + [""]

    lines += ["## Attributed revenue: Meta" + (" vs Triple Whale" if a_tw else "") + " (last 30 days)", "",
              f"Meta spend ${a_spend:,.0f}, Meta-reported revenue ${a_rev:,.0f} "
              f"(ROAS {a_rev / a_spend if a_spend else 0:.2f}).", "",
              ] + (["| Triple Whale model (lifetime window) | revenue | ROAS | share of Meta-reported |",
                    "|---|---:|---:|---:|"] if a_tw else [])
    for model in ("Triple Attribution", "Linear Paid", "First Click", "Last Click"):
        if model in a_tw:
            r = a_tw[model] or 0.0
            ratio = attribution_ratio(a_rev, r)
            share = "n/a" if ratio is None else f"{ratio:.0%}"
            lines.append(f"| {model} | {r:,.0f} | {r / a_spend if a_spend else 0:.2f} | {share} |")
    lines += ["", "_Never add these to Shopify or other channels' revenue: each is a claim on the same orders._", ""]

    report = "\n".join(lines)
    out = Path(args.out) if args.out else ROOT / "reports" / "meta_audit" / f"{today.isoformat()}.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(report, encoding="utf-8")
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass
    print(report)
    print(f"\n(saved to {out})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
