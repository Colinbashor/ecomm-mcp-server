"""Read-only Google Ads audit (skill: .claude/skills/google-ads-audit).

Sibling of meta_ads_audit.py and ga4_tracking_audit.py. Five areas:

  1. TRACKING: auto-tagging (gclid), the account / campaign / ad tracking
     templates (must contain {lpurl}; every {...} must be a ValueTrack
     parameter Google fills in), final URL suffix / UTMs and what GA4's default
     channel rules would make of them, and hard-coded utm_/gclid in ad URLs.
  2. CONVERSION ACTIONS: which actions feed the Conversions column
     (include_in_conversions_metric, not primary_for_goal alone), more than one
     purchase action counted (double count), non-purchase actions counted,
     purchase actions on a fixed default value, attribution model, customer
     data terms (enhanced conversions), and offline conversion-upload health.
  3. RECONCILIATION (warehouse): Google-reported conversions/revenue vs GA4's
     Google channels vs Shopify online, per month. If the warehouse also holds
     Triple Whale tables (tw_ads_daily, tw_attribution_daily: not created by
     this repo), Google spend and ROAS are checked against them too; without
     them those sections are left out.
  4. STRUCTURE & HYGIENE: spend by channel type, budget- and rank-limited
     campaigns (impression share), PMax asset-group strength, RSA ad strength,
     disapproved / limited ads, Merchant Center products that can't serve
     (shopping_product), zero-conversion search terms, negatives, brand vs
     non-brand search-term spend, enabled campaigns that spent nothing.
  5. TRENDS: spend concentration and ROAS / CPA by campaign, last 30 vs the
     prior 30 days and last 90 vs the prior 90.

READ-ONLY by construction: the only service used is GoogleAdsService.search_stream,
every query passes through _gaql(), which refuses anything that isn't a GAQL
SELECT, and the warehouse is opened mode=ro. It never imports
google_ads_mutate.py. Fixes are made in the Google Ads / Merchant Center UI by
whoever runs the Google Ads account.

Optional settings (env or flag): AUDIT_BRAND_REGEX / --brand-regex (brand vs
non-brand split), AUDIT_ALLOWED_DOMAINS / --allowed-domains (email domains that
may hold write access), GOOGLE_ADS_CAMPAIGN_PREFIX / --campaign-prefix (your
campaign naming prefix, used to spot short-lived foreign campaigns), and
--api-identity (the Google user the API runs as, for the access-role check).
Each check that needs one is skipped while it is unset.

    python google_ads_audit.py                 # full audit -> stdout + reports/google_ads_audit/<date>.md
    python google_ads_audit.py --no-api        # warehouse-only checks (3, 4-search-terms, 5)
    python google_ads_audit.py --out C:\\path\\x.md

Always exits 0: this is a report, not a health check.
"""
from __future__ import annotations

import argparse
import os
import re
import sqlite3
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

SEVERITIES = ("CRITICAL", "HIGH", "MEDIUM", "LOW", "INFO")

# ValueTrack parameters Google substitutes in tracking templates / suffixes
# (support.google.com/google-ads/answer/6305348). {_name} custom parameters are
# checked against the campaign's url_custom_parameters separately.
VALUETRACK = frozenset({
    "lpurl", "lpurl+2", "lpurl+3", "unescapedlpurl", "escapedlpurl", "escapedlpurl+2",
    "campaignid", "adgroupid", "creative", "targetid", "keyword", "matchtype", "network",
    "device", "devicemodel", "gclid", "placement", "target", "feeditemid", "extensionid",
    "loc_physical_ms", "loc_interest_ms", "param1", "param2", "random", "adposition",
    "adtype", "merchant_id", "product_channel", "product_country", "product_id",
    "product_language", "product_partition_id", "store_code", "sourceid", "assetgroupid",
    "campaign.name", "campaignname", "adgroupname", "targetid", "gbraid", "wbraid",
    "ifmobile", "ifnotmobile", "ifsearch", "ifcontent",
})
_BRACED = re.compile(r"\{([^{}]*)\}")

# GA4 default channel group, the Google-paid rows (source google + paid medium).
# With auto-tagging GA4 takes google / cpc from the gclid and sorts by campaign
# type: Paid Search, Paid Shopping, Paid Video, Display, Cross-network (PMax,
# Demand Gen). Manual UTMs only matter when auto-tagging is off or a tool
# reads them instead of the gclid (Shopify, Klaviyo, attribution tools).
GA4_GOOGLE_CHANNELS = ("Paid Search", "Paid Shopping", "Cross-network", "Paid Video", "Display")
GA4_PAID_MEDIUM = re.compile(r"^(.*cp.*|ppc|retargeting|paid.*)$", re.I)
GA4_SEARCH_SOURCES = frozenset({"google", "bing", "yahoo", "duckduckgo", "baidu"})

# Brand terms for the brand vs non-brand split, e.g. r"\bacme\b|acme ?outdoors".
DEFAULT_BRAND_REGEX = os.environ.get("AUDIT_BRAND_REGEX") or ""
# Roles the warehouse's own API identity may hold. Standard is enough for
# google_ads_mutate.py, so it is accepted; Admin (which can manage users and
# billing) is flagged. This script itself stays read-only.
API_ROLES_OK = frozenset({"READ_ONLY", "EMAIL_ONLY", "STANDARD"})
# Your staff's and your agency's email domains, comma-separated.
ALLOWED_DOMAINS = frozenset(d.strip().lower() for d in
                            (os.environ.get("AUDIT_ALLOWED_DOMAINS") or "").split(",") if d.strip())
# Your campaigns' naming prefix (e.g. "ACME_"): short-lived campaigns without it
# are reported as possible takeover residue. Empty = every short-lived campaign.
CAMPAIGN_PREFIX = os.environ.get("GOOGLE_ADS_CAMPAIGN_PREFIX") or ""
PURCHASE_CATEGORIES = frozenset({"PURCHASE", "STORE_SALE"})


@dataclass
class Finding:
    severity: str
    area: str
    title: str
    evidence: str
    fix: str
    owner: str
    details: list[str] = field(default_factory=list)


# ---------------------------------------------------------------- pure checks

def template_problems(template: str, *, needs_lpurl: bool = True,
                      custom_params: frozenset[str] = frozenset()) -> list[str]:
    """Problems with a tracking template or final URL suffix ([] = clean)."""
    t = (template or "").strip()
    if not t:
        return []
    problems = []
    if needs_lpurl and not re.search(r"\{(unescaped|escaped)?lpurl(\+\d)?\}", t):
        problems.append("tracking template has no {lpurl}: clicks can't reach the landing page")
    for name in _BRACED.findall(t):
        n = name.strip()
        base = n.split(":", 1)[0]
        if n.startswith("_"):
            if n[1:] not in custom_params:
                problems.append(f"{{{n}}} is a custom parameter not defined on the campaign "
                                "(Google sends it empty)")
        elif base.lower() not in VALUETRACK:
            problems.append(f"{{{n}}} is not a ValueTrack parameter (sent as literal text)")
    leftover = _BRACED.sub("", t)
    if "{" in leftover or "}" in leftover:
        problems.append(f"unbalanced braces in {t!r}: Google won't substitute it")
    return problems


def query_params(s: str) -> dict[str, str]:
    """Parameters from a suffix ('a=1&b=2') or the query of a template/URL."""
    s = (s or "").strip()
    if "?" in s:
        s = s.split("?", 1)[1]
    return {k: v for k, v in parse_qsl(s.lstrip("&"), keep_blank_values=True)}


def ga4_channel_for_utm(source: str | None, medium: str | None) -> str:
    """GA4 default channel for a manual source/medium (Google-relevant subset)."""
    s, m = (source or "").strip().lower(), (medium or "").strip()
    if not s and not m:
        return "(none)"
    if s in GA4_SEARCH_SOURCES and GA4_PAID_MEDIUM.match(m):
        return "Paid Search"
    if s in ("youtube", "youtube.com") and GA4_PAID_MEDIUM.match(m):
        return "Paid Video"
    if GA4_PAID_MEDIUM.match(m):
        return "Paid Other"
    return "not paid"


def tracking_findings(customer: dict, campaigns: list[dict], ads: list[dict]) -> list[Finding]:
    out: list[Finding] = []
    if not customer.get("auto_tagging_enabled"):
        out.append(Finding(
            "CRITICAL", "Tracking", "Auto-tagging is OFF",
            "customer.auto_tagging_enabled = false: no gclid, so GA4 can't attribute "
            "clicks to Google Ads and imported conversions can't match.",
            "Google Ads → Admin → Account settings → Auto-tagging → on.",
            "Google Ads account manager"))
    tpl_rows = [("account", "account", customer.get("tracking_url_template") or "", frozenset())]
    tpl_rows += [("campaign", c["name"], c.get("tracking_url_template") or "",
                  frozenset(c.get("custom_params") or ())) for c in campaigns]
    bad = []
    for level, name, tpl, cp in tpl_rows:
        for p in template_problems(tpl, custom_params=cp):
            bad.append(f"{level} {name}: {p}")
    for a in ads:
        for p in template_problems(a.get("tracking_url_template") or ""):
            bad.append(f"ad {a['id']} ({a['campaign']}): {p}")
    if bad:
        out.append(Finding("HIGH", "Tracking", f"{len(bad)} tracking-template problem(s)",
                           "; ".join(bad[:5]), "Correct the template in Google Ads (account, "
                           "campaign or ad level as listed).", "Google Ads account manager", bad))

    suffixes = {customer.get("final_url_suffix") or ""} | {c.get("final_url_suffix") or ""
                                                          for c in campaigns}
    suffixes.discard("")
    if not suffixes:
        out.append(Finding(
            "LOW", "Tracking", "No final URL suffix: Google clicks carry no utm_* parameters",
            f"Account and all {len(campaigns)} enabled campaigns have an empty final_url_suffix. "
            "GA4 is fine (auto-tagging gclid → google / cpc), but Shopify's order source, "
            "Klaviyo and any tool that reads UTMs (not gclid) see these visits as untagged.",
            "Optional: account-level suffix "
            "`utm_source=google&utm_medium=cpc&utm_campaign={_campaign}` with a {_campaign} "
            "custom parameter per campaign (or `utm_campaign={campaignid}`). Keep GA4's "
            "'manual tagging override' OFF so gclid still wins. Re-check after any change "
            "by a tool that rewrites tracking templates.",
            "Google Ads account manager"))
    for sfx in sorted(suffixes):
        p = query_params(sfx)
        ch = ga4_channel_for_utm(p.get("utm_source"), p.get("utm_medium"))
        probs = template_problems(sfx, needs_lpurl=False)
        if ch not in ("Paid Search", "Paid Video") or probs:
            out.append(Finding(
                "MEDIUM", "Tracking", "Final URL suffix UTMs don't map to a Google paid channel",
                f"suffix `{sfx}` → GA4 channel '{ch}'" + (f"; {'; '.join(probs)}" if probs else ""),
                "Use utm_source=google&utm_medium=cpc.", "Google Ads account manager"))

    hard = [a for a in ads if any(("utm_" in u or "gclid=" in u) for u in a.get("final_urls") or ())]
    if hard:
        out.append(Finding(
            "MEDIUM", "Tracking", f"{len(hard)} ad(s) with utm_/gclid hard-coded in the final URL",
            "; ".join(f"{a['campaign']} ad {a['id']}: {a['final_urls'][0]}" for a in hard[:3]),
            "Move parameters to the suffix/template; a hard-coded gclid poisons attribution.",
            "Google Ads account manager"))
    return out


def conversion_findings(actions: list[dict], activity: dict[str, dict] | None = None) -> list[Finding]:
    """actions: enabled conversion actions (dicts, see _api_snapshot). activity:
    name -> {conversions, value, all_conversions} for the last 30 days."""
    activity = activity or {}
    out: list[Finding] = []
    counted = [a for a in actions if a.get("include_in_conversions")]
    counted_purchase = [a for a in counted if a["category"] in PURCHASE_CATEGORIES]
    if not counted_purchase:
        out.append(Finding(
            "CRITICAL", "Conversions", "No purchase action feeds the Conversions column",
            "Counted actions: " + (", ".join(a["name"] for a in counted) or "none"),
            "Make the Shopify Google & YouTube app's purchase action primary (Goals → Summary).",
            "Google Ads account manager"))
    if len(counted_purchase) > 1:
        out.append(Finding(
            "HIGH", "Conversions",
            f"{len(counted_purchase)} purchase actions are counted: every order can count twice",
            ", ".join(f"{a['name']} ({a['type']})" for a in counted_purchase),
            "Keep one purchase source primary (the Shopify app's Google tag); set the others "
            "to secondary. Smart bidding is optimising to the double count until then.",
            "Google Ads account manager"))
    non_purchase = [a for a in counted if a["category"] not in PURCHASE_CATEGORIES]
    if non_purchase:
        act = sum((activity.get(a["name"]) or {}).get("conversions", 0) for a in non_purchase)
        out.append(Finding(
            "MEDIUM" if act else "LOW", "Conversions",
            f"{len(non_purchase)} non-purchase action(s) count as conversions",
            ", ".join(f"{a['name']} ({a['category']}, default value {a['default_value']:g})"
                      for a in non_purchase)
            + f"; {act:,.0f} counted conversions from them in the last 30 days. Value-based "
              "bidding (Max conversion value / tROAS) treats each as revenue.",
            "Set to secondary unless a campaign is deliberately optimising to it.",
            "Google Ads account manager"))
    for a in counted_purchase:
        if a.get("always_use_default_value"):
            out.append(Finding(
                "HIGH", "Conversions", f"'{a['name']}' records a fixed value, not the order value",
                f"always_use_default_value = true, default {a['default_value']:g}",
                "Send the transaction value from the tag and turn off 'use default value'.",
                "Google Ads account manager / Shopify admin"))
        if a.get("counting_type") == "ONE_PER_CLICK":
            out.append(Finding(
                "LOW", "Conversions", f"Purchase action '{a['name']}' counts one per click",
                "counting_type = ONE_PER_CLICK undercounts repeat orders after one ad click",
                "Set Count → Every.", "Google Ads account manager"))
        if (a.get("attribution_model") or "").endswith("LAST_CLICK"):
            out.append(Finding(
                "LOW", "Conversions", f"Purchase action '{a['name']}' uses last-click attribution",
                f"attribution_model = {a['attribution_model']}",
                "Data-driven is the default for web purchases.", "Google Ads account manager"))
    enabled_purchase = [a for a in actions if a["category"] in PURCHASE_CATEGORIES]
    if len(enabled_purchase) > len(counted_purchase) + 2:
        out.append(Finding(
            "INFO", "Conversions",
            f"{len(enabled_purchase)} enabled purchase actions, {len(counted_purchase)} counted",
            ", ".join(f"{a['name']}{' (counted)' if a.get('include_in_conversions') else ''}"
                      for a in enabled_purchase),
            "Harmless while secondary (they only show in All conversions), but remove the dead "
            "ones so nobody promotes the wrong one by mistake.",
            "Google Ads account manager"))
    goal_only = [a for a in actions if a.get("primary_for_goal") and not a.get("include_in_conversions")]
    if goal_only:
        out.append(Finding(
            "INFO", "Conversions",
            f"{len(goal_only)} action(s) are primary for a goal no campaign uses",
            ", ".join(a["name"] for a in goal_only),
            "No effect today; they would start counting if a campaign adopted that goal.",
            "Google Ads account manager"))
    return out


def reconcile(ours: dict[str, float], theirs: dict[str, float], *, today: date,
              settle_days: int = 3, tolerance: float = 0.01) -> list[dict]:
    """Day/month keyed comparison; a settled key > tolerance apart is flagged."""
    rows = []
    for k in sorted(set(ours) | set(theirs)):
        a, b = round(ours.get(k) or 0.0, 2), round(theirs.get(k) or 0.0, 2)
        diff = round(a - b, 2)
        big = max(abs(a), abs(b))
        rel = abs(diff) / big if big else 0.0
        settled = True
        if len(k) == 10:
            settled = date.fromisoformat(k) <= today - timedelta(days=settle_days)
        rows.append({"key": k, "google": a, "tw": b, "diff": diff, "rel": rel,
                     "settled": settled, "flag": settled and rel > tolerance})
    return rows


def is_brand(term: str, pattern: re.Pattern | None) -> bool:
    return bool(pattern and pattern.search((term or "").lower()))


def is_brand_campaign(name: str, pattern: re.Pattern | None) -> bool:
    """A brand campaign by name: BRAND / _BRD_ / TRADEMARK in it (but not
    NON-BRAND / NONBRAND / _NBD_), or a match for the brand regex."""
    n = (name or "").upper()
    if re.search(r"NON[ _-]?BRAND|_NBD_", n):
        return False
    return "BRAND" in n or "_BRD_" in n or "TRADEMARK" in n or is_brand(name, pattern)


_NON_LATIN1 = re.compile(r"[^\x00-\xff]")


def access_findings(users: list[dict], api_identity: str | None,
                    allowed_domains: frozenset[str],
                    api_roles_ok: frozenset[str] = frozenset({"READ_ONLY", "EMAIL_ONLY"})) -> list[Finding]:
    """users: [{email, role, created, inviter}] from customer_user_access."""
    out: list[Finding] = []
    me = next((u for u in users if api_identity and u["email"].lower() == api_identity.lower()), None)
    if me and me["role"] not in api_roles_ok:
        out.append(Finding(
            "HIGH", "Security", f"The warehouse's API identity has {me['role']} access",
            f"{me['email']} is {me['role']} (granted {me['created']}); allowed here: "
            f"{', '.join(sorted(api_roles_ok))}. Anything more can manage users and billing.",
            "Google Ads → Admin → Access and security → lower this user to Standard (enough for "
            "google_ads_mutate.py) or Read only.",
            "Google Ads admin"))
    outside = [u for u in users if allowed_domains
               and u["email"].split("@")[-1].lower() not in allowed_domains
               and u is not me and u["role"] in ("ADMIN", "STANDARD")]
    if outside:
        out.append(Finding(
            "HIGH", "Security", f"{len(outside)} user(s) with write access outside the allowed domains",
            ", ".join(f"{u['email']} {u['role']} since {u['created']}" for u in outside),
            "Confirm each is known; remove the rest and rotate the admins' passwords / 2SV.",
            "Google Ads admin"))
    return out


def hijack_findings(conversion_actions: list[dict], short_lived: list[dict],
                    prefix: str = "") -> list[Finding]:
    """Residue of an account takeover: non-Latin conversion-action names, and
    campaigns that lived a day or two under a foreign naming scheme."""
    out: list[Finding] = []
    odd = [a for a in conversion_actions if _NON_LATIN1.search(a["name"])]
    if odd:
        counted = [a for a in odd if a.get("include_in_conversions")]
        out.append(Finding(
            "HIGH" if counted else "MEDIUM", "Security",
            f"{len(odd)} conversion action(s) with foreign-script names"
            + (" — counted in Conversions" if counted else ""),
            ", ".join(f"'{a['name']}' ({a['category']}, id {a.get('id', '?')}, "
                      f"{'counted, primary' if a.get('include_in_conversions') else 'not counted'})"
                      for a in odd)
            + ". Check whether your team created it; foreign-script names are a common "
              "account-takeover residue.",
            "Remove the action (Goals → Conversions → select → Remove). If its tag is on the "
            "site anywhere, take it off.", "Google Ads account manager"))
    if short_lived:
        spend = sum(c["spend"] for c in short_lived)
        days = sorted({c["first"] for c in short_lived})
        out.append(Finding(
            "MEDIUM", "Security",
            f"{len(short_lived)} campaign(s)"
            + (f" outside the {prefix} naming scheme" if prefix else "") + " lived ≤ 2 days",
            f"{', '.join(c['name'] for c in short_lived[:6])}{'…' if len(short_lived) > 6 else ''}; "
            f"${spend:,.2f} spent on {', '.join(days)}. Consistent with an account takeover "
            "that was cleaned up (campaigns now REMOVED).",
            "Confirm the incident was closed: every user and linked account reviewed, payment "
            "profile unchanged, auto-apply recommendations off, and the attacker's conversion "
            "actions, audiences and assets removed. Keep a dated note of the incident.",
            "Google Ads admin"))
    return out


def brand_split(terms: list[dict], pattern: re.Pattern | None) -> dict:
    """terms: [{search_term, spend, conversions, revenue}] -> brand vs non-brand totals."""
    agg = {"brand": defaultdict(float), "non_brand": defaultdict(float)}
    for t in terms:
        side = agg["brand" if is_brand(t["search_term"], pattern) else "non_brand"]
        for k in ("spend", "conversions", "revenue", "clicks"):
            side[k] += t.get(k) or 0.0
    total = agg["brand"]["spend"] + agg["non_brand"]["spend"]
    return {"brand": dict(agg["brand"]), "non_brand": dict(agg["non_brand"]),
            "brand_share": agg["brand"]["spend"] / total if total else 0.0}


def wasted_terms(terms: list[dict], min_spend: float) -> tuple[list[dict], float]:
    """Search terms with >= min_spend and no conversions, and all zero-conversion spend."""
    zero = [t for t in terms if (t.get("conversions") or 0) == 0]
    big = sorted((t for t in zero if (t.get("spend") or 0) >= min_spend), key=lambda t: -t["spend"])
    return big, sum(t.get("spend") or 0 for t in zero)


def concentration(spend: dict[str, float], top: int = 1) -> float:
    total = sum(spend.values())
    return sum(sorted(spend.values(), reverse=True)[:top]) / total if total else 0.0


def window_totals(daily: list[dict], start: date, end: date) -> dict[str, dict]:
    """daily rows {date, campaign, spend, conversions, revenue} in [start, end) by campaign."""
    out: dict[str, dict] = defaultdict(lambda: {"spend": 0.0, "conversions": 0.0, "revenue": 0.0})
    for r in daily:
        d = date.fromisoformat(r["date"])
        if start <= d < end:
            for k in ("spend", "conversions", "revenue"):
                out[r["campaign"]][k] += r.get(k) or 0.0
    return dict(out)


def kpis(t: dict) -> dict:
    s, c, v = t.get("spend", 0.0), t.get("conversions", 0.0), t.get("revenue", 0.0)
    return {"spend": s, "conversions": c, "revenue": v,
            "roas": v / s if s else None, "cpa": s / c if c else None}


def trend(daily: list[dict], today: date, days: int) -> list[dict]:
    """Per campaign + TOTAL: KPIs for the last `days` (ending yesterday) vs the prior `days`."""
    end = today
    cur = window_totals(daily, end - timedelta(days=days), end)
    prev = window_totals(daily, end - timedelta(days=2 * days), end - timedelta(days=days))
    rows = []
    for name in sorted(set(cur) | set(prev), key=lambda n: -(cur.get(n) or {}).get("spend", 0)):
        rows.append({"campaign": name, "cur": kpis(cur.get(name, {})), "prev": kpis(prev.get(name, {}))})
    tot = lambda w: {k: sum(v[k] for v in w.values()) for k in ("spend", "conversions", "revenue")}
    rows.append({"campaign": "TOTAL", "cur": kpis(tot(cur)), "prev": kpis(tot(prev))})
    return rows


def tw_verify(google: dict[str, dict], tw: dict[str, dict]) -> list[dict]:
    """google: campaign -> {spend, revenue}; tw: campaign -> {model: {revenue, orders, new}}.
    One row per campaign: Google ROAS beside TW ROAS per model, new-customer share
    (last click) and Google / TW last-click ratio."""
    rows = []
    for name, g in sorted(google.items(), key=lambda kv: -kv[1]["spend"]):
        s = g["spend"]
        if not s:
            continue
        t = tw.get(name, {})
        roas = {m: (v["revenue"] / s) for m, v in t.items()}
        lc = t.get("Last Click") or {}
        rows.append({"campaign": name, "spend": s, "google_roas": g["revenue"] / s, "tw_roas": roas,
                     "new_share": (lc.get("new", 0) / lc["orders"]) if lc.get("orders") else None,
                     "ratio": (g["revenue"] / lc["revenue"]) if lc.get("revenue") else None})
    return rows


def pct_change(a, b):
    return None if a is None or not b else (a - b) / b


def structure_findings(campaigns: list[dict], asset_groups: list[dict], ads: list[dict],
                       products: list[dict], product_spend: dict[str, float],
                       brand_regex: re.Pattern | None) -> list[Finding]:
    out: list[Finding] = []
    # impression share (Search / Shopping only; PMax numbers are not a search auction)
    for c in campaigns:
        if c["channel"] not in ("SEARCH", "SHOPPING") or not c.get("cost"):
            continue
        brand = is_brand_campaign(c["name"], brand_regex)
        lost_b, lost_r, is_ = c.get("lost_budget"), c.get("lost_rank"), c.get("impression_share")
        roas = c["conv_value"] / c["cost"] if c.get("cost") else None
        if lost_b is not None and lost_b >= 0.10:
            out.append(Finding(
                "HIGH" if (roas or 0) >= 2 else "MEDIUM", "Structure",
                f"{c['name']} loses {lost_b:.0%} of impressions to budget",
                f"{c['channel']}, budget ${c.get('budget') or 0:,.0f}/day, 30-day spend "
                f"${c['cost']:,.0f}, Google ROAS {roas:.2f}" + (f", impression share {is_:.0%}" if is_ else "")
                + (f", lost to rank {lost_r:.0%}" if lost_r is not None else ""),
                ("Raise the daily budget — this campaign returns well on Google's numbers and is "
                 "switched off part of the day." if (roas or 0) >= 2 else
                 "Either fund it or tighten it: at this ROAS, set a tROAS so the budget buys "
                 "only the better auctions, rather than just raising the budget.")
                + (" On brand terms, lost impressions hand the click to competitors and resellers "
                   "bidding on your brand." if brand else ""),
                "Google Ads account manager (budget sign-off: marketing)"))
        elif lost_r is not None and lost_r >= 0.30:
            out.append(Finding(
                "MEDIUM", "Structure", f"{c['name']} loses {lost_r:.0%} of impressions to ad rank",
                f"{c['channel']}, impression share {is_ or 0:.0%}",
                "Improve ad strength / Quality Score, or let the bid strategy bid higher.",
                "Google Ads account manager"))
    # enabled, spending nothing
    idle = [c for c in campaigns if not c.get("cost")]
    if idle:
        out.append(Finding(
            "LOW", "Structure", f"{len(idle)} enabled campaign(s) spent $0 in 30 days",
            ", ".join(f"{c['name']} ({c['channel']}, {c.get('primary_status')})" for c in idle),
            "Pause, or find out why it isn't serving (status reasons, budget, assets).",
            "Google Ads account manager"))
    # spending with zero conversions
    for c in campaigns:
        if (c.get("cost") or 0) >= 500 and not c.get("conversions"):
            upper = c["channel"] in ("VIDEO", "DEMAND_GEN", "DISPLAY")
            out.append(Finding(
                "LOW" if upper else "MEDIUM", "Structure",
                f"{c['name']} spent ${c['cost']:,.0f} in 30 days with 0 conversions",
                f"{c['channel']}, {c.get('clicks', 0):,} clicks",
                ("Upper-funnel video: judge it on reach/view metrics or a geo/holdout lift test, "
                 "and make sure it has an end date." if upper else
                 "Check conversion tracking on its landing pages, then pause or rebuild."),
                "Google Ads account manager"))
    # PMax asset groups
    weak = [g for g in asset_groups if g.get("ad_strength") in ("POOR", "AVERAGE", "PENDING", "UNSPECIFIED")
            or g.get("primary_status") not in ("ELIGIBLE", None)]
    if weak:
        out.append(Finding(
            "MEDIUM", "Structure", f"{len(weak)} PMax asset group(s) weak or not eligible",
            "; ".join(f"{g['campaign']} / {g['name']}: {g.get('ad_strength')} {g.get('primary_status')}"
                      for g in weak),
            "Add the missing headlines/images/videos until ad strength is Good+.",
            "Google Ads account manager (creative: brand team)"))
    # ads
    rsas = [a for a in ads if a.get("type") == "RESPONSIVE_SEARCH_AD"]
    poor = [a for a in rsas if a.get("ad_strength") in ("POOR", "AVERAGE")]
    if poor:
        out.append(Finding(
            "MEDIUM" if any(a["ad_strength"] == "POOR" for a in poor) else "LOW", "Structure",
            f"{len(poor)} of {len(rsas)} enabled RSAs have Poor/Average ad strength",
            ", ".join(f"{k} {v}" for k, v in Counter(f"{a['campaign']}:{a['ad_strength']}" for a in poor).most_common(6)),
            "Add distinct headlines (aim for 10-15) and descriptions; fewer pins.",
            "Google Ads account manager"))
    disapproved = [a for a in ads if a.get("approval_status") == "DISAPPROVED"]
    limited = [a for a in ads if a.get("approval_status") == "APPROVED_LIMITED"]
    if disapproved:
        out.append(Finding(
            "HIGH", "Structure", f"{len(disapproved)} enabled ad(s) disapproved",
            ", ".join(f"{a['campaign']} ad {a['id']}" for a in disapproved[:6]),
            "Fix the policy issue shown in Ads & assets and resubmit.", "Google Ads account manager"))
    if limited:
        out.append(Finding(
            "LOW", "Structure", f"{len(limited)} ad(s) approved (limited)",
            ", ".join(f"{a['campaign']} ad {a['id']}" for a in limited[:6]),
            "Check the limitation (often trademark or health claims) in Ads & assets.",
            "Google Ads account manager"))
    # Merchant Center products
    if products:
        bad = [p for p in products if p.get("status") != "ELIGIBLE"]
        issue_counts = Counter(i for p in bad for i in (p.get("issues") or ["(no issue given)"]))
        non_stock = [p for p in bad if any("out_of_stock" not in i for i in (p.get("issues") or ["x"]))]
        lost_spend = sum(product_spend.get(p["item_id"], 0.0) for p in bad)
        if bad:
            out.append(Finding(
                "MEDIUM" if non_stock else "LOW", "Merchant Center",
                f"{len(bad)} of {len(products)} products can't serve in Shopping/PMax",
                ", ".join(f"{k} ×{v}" for k, v in issue_counts.most_common(6))
                + f"; these items took ${lost_spend:,.0f} of Shopping/PMax spend in the last 30 days",
                ("Out-of-stock items: restock or accept. Other issues: fix in Merchant Center → "
                 "Products → Needs attention." if non_stock else
                 "All are out of stock: a supply issue, not a feed issue. Check the best sellers "
                 "among them with ops."),
                "Shopify / Merchant Center admin (stock: ops)",
                [f"{p['item_id']}: {p.get('title', '')[:80]} — {', '.join(p.get('issues') or [])}" for p in bad]))
    return out


# ---------------------------------------------------------------- I/O (API)

def _gaql(svc, customer_id: str, query: str) -> list:
    """The only door to the API. GAQL SELECTs only: this script never writes."""
    if not query.lstrip().upper().startswith("SELECT"):
        raise ValueError("google_ads_audit is read-only: only GAQL SELECT is allowed")
    rows = []
    for batch in svc.search_stream(customer_id=customer_id, query=query):
        rows += list(batch.results)
    return rows


def _enum(v) -> str:
    return getattr(v, "name", str(v))


Q = {
    "customer": """SELECT customer.descriptive_name, customer.currency_code,
        customer.auto_tagging_enabled, customer.tracking_url_template, customer.final_url_suffix,
        customer.conversion_tracking_setting.accepted_customer_data_terms,
        customer.conversion_tracking_setting.conversion_tracking_status FROM customer""",
    "campaigns": """SELECT campaign.id, campaign.name, campaign.advertising_channel_type,
        campaign.primary_status, campaign.primary_status_reasons, campaign.bidding_strategy_type,
        campaign.tracking_url_template, campaign.final_url_suffix, campaign.url_custom_parameters,
        campaign_budget.amount_micros, campaign.maximize_conversion_value.target_roas,
        campaign.target_roas.target_roas FROM campaign WHERE campaign.status = 'ENABLED'""",
    "campaign_metrics": """SELECT campaign.id, metrics.cost_micros, metrics.clicks,
        metrics.conversions, metrics.conversions_value, metrics.search_impression_share,
        metrics.search_budget_lost_impression_share, metrics.search_rank_lost_impression_share
        FROM campaign WHERE campaign.status = 'ENABLED' AND segments.date DURING LAST_30_DAYS""",
    "conversion_actions": """SELECT conversion_action.id, conversion_action.name, conversion_action.type,
        conversion_action.category, conversion_action.origin, conversion_action.primary_for_goal,
        conversion_action.include_in_conversions_metric, conversion_action.counting_type,
        conversion_action.value_settings.default_value,
        conversion_action.value_settings.always_use_default_value,
        conversion_action.attribution_model_settings.attribution_model,
        conversion_action.click_through_lookback_window_days
        FROM conversion_action WHERE conversion_action.status = 'ENABLED'""",
    "uploads": """SELECT offline_conversion_upload_conversion_action_summary.conversion_action_name,
        offline_conversion_upload_conversion_action_summary.status,
        offline_conversion_upload_conversion_action_summary.total_event_count,
        offline_conversion_upload_conversion_action_summary.successful_event_count
        FROM offline_conversion_upload_conversion_action_summary""",
    "asset_groups": """SELECT campaign.name, asset_group.name, asset_group.ad_strength,
        asset_group.primary_status FROM asset_group
        WHERE asset_group.status = 'ENABLED' AND campaign.status = 'ENABLED'""",
    "ads": """SELECT campaign.name, ad_group_ad.ad.id, ad_group_ad.ad.type, ad_group_ad.ad_strength,
        ad_group_ad.policy_summary.approval_status, ad_group_ad.ad.final_urls,
        ad_group_ad.ad.tracking_url_template FROM ad_group_ad
        WHERE ad_group_ad.status = 'ENABLED' AND ad_group.status = 'ENABLED'
        AND campaign.status = 'ENABLED'""",
    "products": """SELECT shopping_product.item_id, shopping_product.title, shopping_product.status,
        shopping_product.issues FROM shopping_product""",
    "negatives": """SELECT campaign.name, campaign_criterion.type FROM campaign_criterion
        WHERE campaign.status = 'ENABLED' AND campaign_criterion.negative = TRUE""",
    "users": """SELECT customer_user_access.email_address, customer_user_access.access_role,
        customer_user_access.access_creation_date_time, customer_user_access.inviter_user_email_address
        FROM customer_user_access""",
    "shared_sets": """SELECT campaign.name, shared_set.name, shared_set.type, shared_set.member_count
        FROM campaign_shared_set WHERE campaign.status = 'ENABLED'
        AND campaign_shared_set.status = 'ENABLED'""",
}


def _api_snapshot() -> dict:
    from warehouse.connectors import google_ads
    svc = google_ads._client().get_service("GoogleAdsService")
    cid = os.environ["GOOGLE_ADS_CUSTOMER_ID"].replace("-", "").strip()
    run = lambda k: _gaql(svc, cid, Q[k])
    snap: dict = {"customer_id": cid, "errors": {}}

    def safe(key, fn):
        try:
            snap[key] = fn()
        except Exception as e:                       # one bad grain shouldn't sink the report
            snap[key] = [] if key != "customer" else {}
            snap["errors"][key] = str(e).splitlines()[0][:200]

    def customer():
        c = run("customer")[0].customer
        return {"name": c.descriptive_name, "currency": c.currency_code,
                "auto_tagging_enabled": c.auto_tagging_enabled,
                "tracking_url_template": c.tracking_url_template,
                "final_url_suffix": c.final_url_suffix,
                "accepted_customer_data_terms": c.conversion_tracking_setting.accepted_customer_data_terms,
                "conversion_tracking_status": _enum(c.conversion_tracking_setting.conversion_tracking_status)}

    def campaigns():
        m = {r.campaign.id: r.metrics for r in run("campaign_metrics")}
        out = []
        for r in run("campaigns"):
            c, x = r.campaign, m.get(r.campaign.id)
            is_search = _enum(c.advertising_channel_type) in ("SEARCH", "SHOPPING")
            share = lambda v: (v if is_search and x is not None and v else None)
            out.append({
                "id": str(c.id), "name": c.name, "channel": _enum(c.advertising_channel_type),
                "primary_status": _enum(c.primary_status),
                "status_reasons": [_enum(v) for v in c.primary_status_reasons],
                "bidding": _enum(c.bidding_strategy_type),
                "target_roas": c.maximize_conversion_value.target_roas or c.target_roas.target_roas or None,
                "tracking_url_template": c.tracking_url_template, "final_url_suffix": c.final_url_suffix,
                "custom_params": [p.key for p in c.url_custom_parameters],
                "budget": r.campaign_budget.amount_micros / 1e6,
                "cost": (x.cost_micros / 1e6) if x else 0.0, "clicks": x.clicks if x else 0,
                "conversions": x.conversions if x else 0.0, "conv_value": x.conversions_value if x else 0.0,
                "impression_share": share(x.search_impression_share) if x else None,
                "lost_budget": share(x.search_budget_lost_impression_share) if x else None,
                "lost_rank": share(x.search_rank_lost_impression_share) if x else None})
        return out

    def conversion_actions():
        return [{"id": str(a.id), "name": a.name, "type": _enum(a.type_), "category": _enum(a.category),
                 "origin": _enum(a.origin), "primary_for_goal": a.primary_for_goal,
                 "include_in_conversions": a.include_in_conversions_metric,
                 "counting_type": _enum(a.counting_type),
                 "default_value": a.value_settings.default_value,
                 "always_use_default_value": a.value_settings.always_use_default_value,
                 "attribution_model": _enum(a.attribution_model_settings.attribution_model),
                 "lookback_days": a.click_through_lookback_window_days}
                for a in (r.conversion_action for r in run("conversion_actions"))]

    def uploads():
        return [{"name": u.conversion_action_name, "status": _enum(u.status),
                 "total": u.total_event_count, "ok": u.successful_event_count}
                for u in (r.offline_conversion_upload_conversion_action_summary for r in run("uploads"))]

    def asset_groups():
        return [{"campaign": r.campaign.name, "name": r.asset_group.name,
                 "ad_strength": _enum(r.asset_group.ad_strength),
                 "primary_status": _enum(r.asset_group.primary_status)} for r in run("asset_groups")]

    def ads():
        return [{"campaign": r.campaign.name, "id": str(r.ad_group_ad.ad.id),
                 "type": _enum(r.ad_group_ad.ad.type_), "ad_strength": _enum(r.ad_group_ad.ad_strength),
                 "approval_status": _enum(r.ad_group_ad.policy_summary.approval_status),
                 "final_urls": list(r.ad_group_ad.ad.final_urls),
                 "tracking_url_template": r.ad_group_ad.ad.tracking_url_template} for r in run("ads")]

    def products():
        return [{"item_id": p.item_id, "title": p.title, "status": _enum(p.status),
                 "issues": [i.error_code for i in p.issues if _enum(i.ads_severity) == "ERROR"]
                 or [i.error_code for i in p.issues]}
                for p in (r.shopping_product for r in run("products"))]

    def negatives():
        return Counter((r.campaign.name, _enum(r.campaign_criterion.type_)) for r in run("negatives"))

    def users():
        return [{"email": u.email_address, "role": _enum(u.access_role),
                 "created": u.access_creation_date_time, "inviter": u.inviter_user_email_address}
                for u in (r.customer_user_access for r in run("users"))]

    def shared_sets():
        return [{"campaign": r.campaign.name, "name": r.shared_set.name, "type": _enum(r.shared_set.type_),
                 "members": r.shared_set.member_count} for r in run("shared_sets")]

    for k, fn in [("customer", customer), ("campaigns", campaigns),
                  ("conversion_actions", conversion_actions), ("uploads", uploads),
                  ("asset_groups", asset_groups), ("ads", ads), ("products", products),
                  ("negatives", negatives), ("shared_sets", shared_sets), ("users", users)]:
        safe(k, fn)
    return snap


# ---------------------------------------------------------------- I/O (warehouse, read-only)

def _connect_ro():
    from warehouse import db
    return db.connect_readonly()          # mode=ro: this script never writes


def _has_table(conn, name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type IN ('table','view') AND name=?",
                        (name,)).fetchone() is not None


def _warehouse(conn, today: date, prefix: str = CAMPAIGN_PREFIX) -> dict:
    """Everything the warehouse checks read. Triple Whale rows ("tw_*") are
    read only when those tables exist; otherwise they stay empty and
    w["has_tw"] is False."""
    missing: set[str] = set()

    def q(s, *a):
        """A missing table (a sync never run) reads as no rows, noted once."""
        try:
            return conn.execute(s, a).fetchall()
        except sqlite3.OperationalError as e:
            if "no such table" not in str(e):
                raise
            missing.add(str(e).split(":", 1)[1].strip())
            return []
    has_tw = _has_table(conn, "tw_ads_daily") and _has_table(conn, "tw_attribution_daily")
    tq = q if has_tw else (lambda s, *a: [])
    t = today.isoformat()
    d30 = (today - timedelta(days=30)).isoformat()
    m12 = (today.replace(day=1) - timedelta(days=330)).replace(day=1).isoformat()
    m1 = today.replace(day=1).isoformat()
    tw_ch = "channel IN ('google-ads','youtube')"
    w: dict = {"has_tw": has_tw, "missing_tables": missing}
    w["day_g"] = dict(q("SELECT date, SUM(spend) FROM ad_metrics WHERE platform='google' "
                        "AND date >= ? AND date < ? GROUP BY 1", d30, t))
    w["day_t"] = dict(tq(f"SELECT date, SUM(spend) FROM tw_ads_daily WHERE {tw_ch} "
                        "AND date >= ? AND date < ? GROUP BY 1", d30, t))
    w["mon_g"] = dict(q("SELECT substr(date,1,7), SUM(spend) FROM ad_metrics WHERE platform='google' "
                        "AND date >= ? AND date < ? GROUP BY 1", m12, m1))
    w["mon_t"] = dict(tq(f"SELECT substr(date,1,7), SUM(spend) FROM tw_ads_daily WHERE {tw_ch} "
                        "AND date >= ? AND date < ? GROUP BY 1", m12, m1))
    w["daily"] = [{"date": d, "campaign": c, "spend": s or 0.0, "conversions": cv or 0.0, "revenue": r or 0.0}
                  for d, c, s, cv, r in q(
                      "SELECT date, COALESCE(campaign_name, campaign_id), SUM(spend), SUM(conversions), "
                      "SUM(revenue) FROM ad_metrics WHERE platform='google' AND date >= ? AND date < ? "
                      "GROUP BY 1,2", (today - timedelta(days=180)).isoformat(), t)]
    w["channel_type_90"] = q("SELECT COALESCE(campaign_type,'?'), SUM(spend), SUM(conversions), SUM(revenue) "
                             "FROM ad_metrics WHERE platform='google' AND date >= ? AND date < ? "
                             "GROUP BY 1 ORDER BY 2 DESC", (today - timedelta(days=90)).isoformat(), t)
    # campaigns that lived <= 2 days in the last year outside your naming prefix (takeover residue)
    w["short_lived"] = [{"id": i, "name": n, "first": f, "last": l, "spend": s or 0.0}
                        for i, n, f, l, s in q(
                            "SELECT campaign_id, MAX(campaign_name), MIN(date), MAX(date), SUM(spend) "
                            "FROM ad_metrics WHERE platform='google' GROUP BY 1 "
                            "HAVING MIN(date) >= ? AND julianday(MAX(date)) - julianday(MIN(date)) <= 1 "
                            "AND MAX(date) < ? ORDER BY 3",
                            (today - timedelta(days=365)).isoformat(), (today - timedelta(days=7)).isoformat())
                        if not (prefix and (n or "").upper().startswith(prefix.upper()))]
    w["channel_type_30"] = q("SELECT COALESCE(campaign_type,'?'), SUM(spend), SUM(conversions), SUM(revenue) "
                             "FROM ad_metrics WHERE platform='google' AND date >= ? AND date < ? "
                             "GROUP BY 1 ORDER BY 2 DESC", d30, t)
    # monthly measurement comparison, last 3 full months
    m3 = (today.replace(day=1) - timedelta(days=62)).replace(day=1).isoformat()
    chans = ",".join(f"'{c}'" for c in GA4_GOOGLE_CHANNELS)
    g = {m: (s, c, r) for m, s, c, r in q(
        "SELECT substr(date,1,7), SUM(spend), SUM(conversions), SUM(revenue) FROM ad_metrics "
        "WHERE platform='google' AND date >= ? AND date < ? GROUP BY 1", m3, m1)}
    ga = {m: (p, r) for m, p, r in q(
        f"SELECT substr(date,1,7), SUM(purchases), SUM(revenue) FROM ga_metrics "
        f"WHERE channel IN ({chans}) AND date >= ? AND date < ? GROUP BY 1", m3, m1)}
    shop = {m: (n, s) for m, n, s in q(
        "SELECT substr(order_date,1,7), COUNT(DISTINCT order_id), SUM(total) FROM orders "
        "WHERE platform='shopify' AND source IN ('web','checkout_next') AND order_date >= ? "
        "AND order_date < ? GROUP BY 1", m3, m1)}
    tw = defaultdict(dict)
    for m, model, n, r in tq(
            "SELECT substr(date,1,7), model, SUM(orders_quantity), SUM(order_revenue) FROM tw_attribution_daily "
            f"WHERE {tw_ch} AND attribution_window='lifetime' AND model IN ('Last Click','Triple Attribution') "
            "AND date >= ? AND date < ? GROUP BY 1,2", m3, m1):
        tw[m][model] = (n or 0, r or 0.0)
    w["measure"] = [{"month": m, "spend": g.get(m, (0, 0, 0))[0] or 0.0,
                     "g_conv": g.get(m, (0, 0, 0))[1] or 0.0, "g_rev": g.get(m, (0, 0, 0))[2] or 0.0,
                     "ga_purch": ga.get(m, (0, 0))[0] or 0, "ga_rev": ga.get(m, (0, 0))[1] or 0.0,
                     "tw_lc": tw[m].get("Last Click", (0, 0.0)), "tw_ta": tw[m].get("Triple Attribution", (0, 0.0)),
                     "shop_orders": shop.get(m, (0, 0))[0] or 0, "shop_sales": shop.get(m, (0, 0))[1] or 0.0}
                    for m in sorted(set(g) | set(ga) | set(shop))]
    w["terms"] = [{"search_term": s, "campaign": c, "spend": sp or 0.0, "clicks": cl or 0,
                   "conversions": cv or 0.0, "revenue": r or 0.0}
                  for s, c, sp, cl, cv, r in q(
                      "SELECT search_term, MIN(campaign_name), SUM(spend), SUM(clicks), SUM(conversions), "
                      "SUM(revenue) FROM google_search_terms WHERE date >= ? AND date < ? GROUP BY 1",
                      d30, t)]
    tw_max = (tq("SELECT MAX(date) FROM tw_attribution_daily") or [(None,)])[0][0] or t
    v_end = min(tw_max, (today - timedelta(days=1)).isoformat())
    v_start = (date.fromisoformat(v_end) - timedelta(days=29)).isoformat()
    w["verify_window"] = (v_start, v_end)
    w["verify_google"] = {n: {"spend": s or 0.0, "revenue": r or 0.0} for n, s, r in q(
        "SELECT campaign_name, SUM(spend), SUM(revenue) FROM ad_metrics WHERE platform='google' "
        "AND date BETWEEN ? AND ? GROUP BY 1", v_start, v_end)}
    vt: dict = defaultdict(dict)
    for n, m, r, o, nc in tq(
            f"SELECT campaign_name, model, SUM(order_revenue), SUM(orders_quantity), SUM(new_customer_orders) "
            f"FROM tw_attribution_daily WHERE {tw_ch} AND attribution_window='lifetime' "
            "AND model IN ('Last Click','First Click','Triple Attribution') AND date BETWEEN ? AND ? "
            "GROUP BY 1,2", v_start, v_end):
        vt[n][m] = {"revenue": r or 0.0, "orders": o or 0.0, "new": nc or 0.0}
    w["verify_tw"] = dict(vt)
    w["conv_actions_30"] = {n: {"conversions": c or 0.0, "value": v or 0.0, "all_conversions": a or 0.0}
                            for n, c, v, a in q(
                                "SELECT conversion_action, SUM(conversions), SUM(conversions_value), "
                                "SUM(all_conversions) FROM google_conversion_actions_daily "
                                "WHERE date >= ? AND date < ? GROUP BY 1", d30, t)}
    w["product_spend_30"] = dict(q("SELECT product_item_id, SUM(spend) FROM google_shopping_products "
                                   "WHERE date >= ? AND date < ? GROUP BY 1", d30, t))
    return w


# ---------------------------------------------------------------- findings from warehouse

def warehouse_findings(w: dict, today: date, brand_re: re.Pattern | None, min_waste: float) -> list[Finding]:
    out: list[Finding] = []
    if w.get("missing_tables"):
        out.append(Finding(
            "INFO", "Audit", f"{len(w['missing_tables'])} warehouse table(s) missing: those checks are empty",
            ", ".join(sorted(w["missing_tables"])),
            "Run the syncs that create them (google_ads_detail_sync.py for google_*, ga4_sync.py for "
            "ga_metrics, the Shopify sync for orders); see docs/google-ads.md.",
            "Analytics (warehouse)"))
    flagged = []
    if w.get("has_tw", True):        # no Triple Whale tables: nothing to reconcile against
        day = reconcile(w["day_g"], w["day_t"], today=today)
        mon = reconcile(w["mon_g"], w["mon_t"], today=today)
        flagged = [r for r in day + mon if r["flag"]]
    if flagged:
        out.append(Finding(
            "MEDIUM", "Reconciliation", f"Google spend vs Triple Whale: {len(flagged)} period(s) > 1% apart",
            "; ".join(f"{r['key']}: Google {r['google']:,.2f} vs TW {r['tw']:,.2f}" for r in flagged[:5]),
            "Check TW's Google integration (accounts connected, YouTube split into its own TW channel) "
            "and re-run run_sync.py --only google for the days.",
            "Analytics (warehouse / Triple Whale)"))
    for m in w["measure"][-1:]:
        if m["ga_rev"] and m["g_rev"] / m["ga_rev"] > 1.5:
            out.append(Finding(
                "MEDIUM", "Reconciliation",
                f"{m['month']}: Google claims {m['g_rev'] / m['ga_rev']:.1f}× the revenue GA4 gives Google",
                f"Google Ads ${m['g_rev']:,.0f} / {m['g_conv']:,.0f} conv; GA4 Google channels "
                f"${m['ga_rev']:,.0f} / {m['ga_purch']:,.0f} purchases; "
                + (f"TW last-click ${m['tw_lc'][1]:,.0f}; " if w.get("has_tw") else "")
                + f"Shopify online ${m['shop_sales']:,.0f}",
                "Expected gap (data-driven attribution, view-through, cross-device, consent modelling), "
                "but don't set budgets or tROAS from Google ROAS alone: use GA4 ROAS, an independent "
                "attribution tool or a lift test.",
                "Marketing (reporting)"))
    split = brand_split(w["terms"], brand_re)
    b, nb = split["brand"], split["non_brand"]
    if brand_re and b.get("spend", 0) + nb.get("spend", 0):
        roas = lambda s: (s.get("revenue", 0) / s["spend"]) if s.get("spend") else 0
        out.append(Finding(
            "MEDIUM" if split["brand_share"] >= 0.5 else "INFO", "Structure",
            f"Brand terms take {split['brand_share']:.0%} of search-term spend",
            f"brand ${b.get('spend', 0):,.0f} (ROAS {roas(b):.1f}) vs non-brand ${nb.get('spend', 0):,.0f} "
            f"(ROAS {roas(nb):.1f}), last 30 days, Search + Shopping search terms",
            "Brand clicks are mostly people who'd find you anyway: report brand and non-brand ROAS "
            "separately, keep brand on a capped budget, and grow non-brand deliberately.",
            "Google Ads account manager / marketing"))
    big, zero_spend = wasted_terms(w["terms"], min_waste)
    total = sum(t["spend"] for t in w["terms"])
    if total and zero_spend / total >= 0.15:
        out.append(Finding(
            "MEDIUM", "Structure",
            f"{zero_spend / total:.0%} of search-term spend (${zero_spend:,.0f}) bought no conversion",
            f"{len(big)} term(s) ≥ ${min_waste:,.0f} with 0 conversions; top: "
            + ", ".join(f"'{t['search_term']}' ${t['spend']:,.0f}" for t in big[:5]),
            "Review the list and add irrelevant ones as negatives (a shared negative-keyword list).",
            "Google Ads account manager",
            [f"{t['search_term']} — ${t['spend']:,.2f}, {t['clicks']:,} clicks ({t['campaign']})" for t in big[:40]]))
    for typ, s, c, r in w.get("channel_type_90") or ():
        if typ in ("VIDEO", "DEMAND_GEN", "DISPLAY") and (s or 0) >= 5000 and (r or 0) / s < 1:
            out.append(Finding(
                "MEDIUM", "Trends", f"{typ} spent ${s:,.0f} in 90 days at Google ROAS {(r or 0) / s:.2f}",
                f"{c or 0:,.0f} conversions, ${r or 0:,.0f} conversion value — this is what pulled the "
                "account's 90-day ROAS down.",
                "Fine if it's deliberate brand-building, but it needs its own success measure "
                "(brand-search lift, a geo holdout, or view-through) and a cap, decided before "
                "the next flight.", "Marketing + Google Ads account manager"))
    for r in tw_verify(w.get("verify_google") or {}, w.get("verify_tw") or {}):
        if r["spend"] >= 1000 and r["ratio"] and r["ratio"] >= 1.4:
            lc = r["tw_roas"].get("Last Click", 0)
            out.append(Finding(
                "MEDIUM", "Reconciliation",
                f"{r['campaign']}: Google ROAS {r['google_roas']:.2f} vs Triple Whale last-click {lc:.2f}",
                f"{w['verify_window'][0]}..{w['verify_window'][1]}, spend ${r['spend']:,.0f}; Google credits "
                f"{r['ratio']:.1f}x TW's last-click revenue (TW first-click "
                f"{r['tw_roas'].get('First Click', 0):.2f}, Triple {r['tw_roas'].get('Triple Attribution', 0):.2f}).",
                "Judge this campaign on TW ROAS. PMax claiming far more than TW usually means view-through "
                "or brand-search credit: check brand exclusions on PMax.",
                "Marketing + Google Ads account manager"))
    camp30 = window_totals(w["daily"], today - timedelta(days=30), today)
    share = concentration({k: v["spend"] for k, v in camp30.items()}, top=2)
    if share >= 0.6:
        top2 = sorted(camp30.items(), key=lambda kv: -kv[1]["spend"])[:2]
        out.append(Finding(
            "INFO", "Trends", f"Two campaigns carry {share:.0%} of Google spend",
            ", ".join(f"{n} ${v['spend']:,.0f}" for n, v in top2),
            "Concentration itself is fine; it means those two campaigns' budgets and brand "
            "dependence decide the account.", "Marketing"))
    for days in (30, 90):
        tot = trend(w["daily"], today, days)[-1]
        ch = pct_change(tot["cur"]["roas"], tot["prev"]["roas"])
        if ch is not None and ch <= -0.20:
            out.append(Finding(
                "MEDIUM", "Trends", f"Google ROAS down {-ch:.0%} (last {days} vs prior {days} days)",
                f"{tot['prev']['roas']:.2f} → {tot['cur']['roas']:.2f}; spend "
                f"${tot['prev']['spend']:,.0f} → ${tot['cur']['spend']:,.0f}",
                "See the per-campaign trend table for which campaign moved.",
                "Google Ads account manager"))
    return out


def api_extra_findings(snap: dict) -> list[Finding]:
    out: list[Finding] = []
    cust = snap.get("customer") or {}
    if cust and not cust.get("accepted_customer_data_terms"):
        out.append(Finding(
            "MEDIUM", "Conversions", "Customer data terms not accepted: enhanced conversions can't run",
            "customer.conversion_tracking_setting.accepted_customer_data_terms = false",
            "Goals → Settings → Enhanced conversions: accept the terms, turn on for web "
            "(the Shopify Google & YouTube app sends hashed email).",
            "Google Ads account manager"))
    # one action can have several upload clients (rows); it's healthy if any row is
    by_name: dict[str, list[dict]] = defaultdict(list)
    for u in snap.get("uploads") or ():
        by_name[u["name"]].append(u)
    bad_up = [rows[0] for rows in by_name.values()
              if not any(u["status"] in ("EXCELLENT", "GOOD") for u in rows)]
    if bad_up:
        out.append(Finding(
            "MEDIUM", "Conversions", f"{len(bad_up)} conversion upload(s) unhealthy",
            ", ".join(f"{u['name']}: {u['status']} ({u['ok']}/{u['total']})" for u in bad_up),
            "Check the uploading tool in Goals → Uploads → Diagnostics.",
            "Analytics (conversion uploader)"))
    neg = snap.get("negatives") or Counter()
    shared = snap.get("shared_sets") or []
    search = [c for c in snap.get("campaigns") or () if c["channel"] == "SEARCH"]
    no_neg = [c["name"] for c in search
              if not neg.get((c["name"], "KEYWORD")) and not any(s["campaign"] == c["name"]
                                                                  and s["type"] == "NEGATIVE_KEYWORDS"
                                                                  for s in shared)]
    if no_neg:
        out.append(Finding("MEDIUM", "Structure", f"{len(no_neg)} Search campaign(s) with no negatives",
                           ", ".join(no_neg), "Attach a shared negative-keyword list.",
                           "Google Ads account manager"))
    for k, e in (snap.get("errors") or {}).items():
        out.append(Finding("INFO", "Audit", f"Could not read {k}", e,
                           "Re-run; if it persists the field may have moved in this API version.",
                           "Analytics (warehouse)"))
    return out


# ---------------------------------------------------------------- render

def _money(x) -> str:
    return "—" if x is None else f"${x:,.0f}"


def _r(x, fmt="{:.2f}") -> str:
    return "—" if x is None else fmt.format(x)


def render(today: date, findings: list[Finding], snap: dict | None, w: dict, brand_re: re.Pattern | None) -> str:
    order = {s: i for i, s in enumerate(SEVERITIES)}
    findings = sorted(findings, key=lambda f: (order[f.severity], f.area))
    cust = (snap or {}).get("customer") or {}
    L = [f"# Google Ads audit — {today.isoformat()}", "",
         f"Account `{(snap or {}).get('customer_id') or os.environ.get('GOOGLE_ADS_CUSTOMER_ID', '?')}`"
         + (f" ({cust.get('name')}, {cust.get('currency')})" if cust else "")
         + " · read-only (GAQL SELECT only; nothing in the account was changed).", "",
         "## Findings, most severe first", "",
         "| # | severity | area | finding | owner |", "|---:|---|---|---|---|"]
    L += [f"| {i} | {f.severity} | {f.area} | {f.title} | {f.owner} |" for i, f in enumerate(findings, 1)]
    L.append("")
    for i, f in enumerate(findings, 1):
        L += [f"### {i}. [{f.severity}] {f.title}", "", f"- **Evidence:** {f.evidence}",
              f"- **Fix:** {f.fix}", f"- **Who:** {f.owner}", ""]
        if f.details:
            L += ["<details><summary>detail</summary>", ""] + [f"- {d}" for d in f.details] + ["", "</details>", ""]

    if snap:
        L += ["## Tracking", "",
              f"- Auto-tagging (gclid): **{'on' if cust.get('auto_tagging_enabled') else 'OFF'}**",
              f"- Account tracking template: `{cust.get('tracking_url_template') or '(none)'}`",
              f"- Account final URL suffix: `{cust.get('final_url_suffix') or '(none)'}`"]
        tpls = Counter(c.get("tracking_url_template") or "(inherits account)" for c in snap.get("campaigns") or ())
        L += [f"- Campaign templates: " + "; ".join(f"{n}× `{t}`" for t, n in tpls.items()), ""]
        L += ["## Conversion actions (enabled)", "",
              "| action | category | type | counted | primary | value | model | lookback | 30d conv | 30d all conv |",
              "|---|---|---|---|---|---|---|---:|---:|---:|"]
        act = w.get("conv_actions_30") or {}
        for a in sorted(snap.get("conversion_actions") or (), key=lambda a: (not a["include_in_conversions"], a["category"], a["name"])):
            x = act.get(a["name"], {})
            val = f"default {a['default_value']:g}" + (" (always)" if a["always_use_default_value"] else "")
            L.append(f"| {a['name']} | {a['category']} | {a['type']} | {'**yes**' if a['include_in_conversions'] else 'no'} "
                     f"| {'yes' if a['primary_for_goal'] else 'no'} | {val} | {a['attribution_model']} | "
                     f"{a['lookback_days']} | {x.get('conversions', 0):,.0f} | {x.get('all_conversions', 0):,.0f} |")
        L += ["", f"Customer data terms accepted (enhanced conversions possible): "
                  f"**{cust.get('accepted_customer_data_terms')}**. Uploads: "
              + (", ".join(f"{u['name']} {u['status']} ({u['ok']}/{u['total']})" for u in snap.get("uploads") or ())
                 or "none"), ""]
        L += ["## Campaigns (enabled, last 30 days)", "",
              "| campaign | type | bidding | tROAS | budget/day | spend | conv | conv value | ROAS | IS | lost budget | lost rank | status |",
              "|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|"]
        for c in sorted(snap.get("campaigns") or (), key=lambda c: -c["cost"]):
            L.append(f"| {c['name']} | {c['channel']} | {c['bidding']} | {_r(c['target_roas'])} | "
                     f"{_money(c['budget'])} | {_money(c['cost'])} | {c['conversions']:,.0f} | "
                     f"{_money(c['conv_value'])} | {_r(c['conv_value'] / c['cost'] if c['cost'] else None)} | "
                     f"{_r(c['impression_share'], '{:.0%}')} | {_r(c['lost_budget'], '{:.0%}')} | "
                     f"{_r(c['lost_rank'], '{:.0%}')} | {c['primary_status']} |")
        L += ["", "Asset groups: " + ("; ".join(f"{g['campaign']} / {g['name']} {g['ad_strength']}"
                                                 for g in snap.get("asset_groups") or ()) or "none"),
              "", "Ad strength (enabled ads): " + ", ".join(
                  f"{k} {v}" for k, v in Counter(a["ad_strength"] for a in snap.get("ads") or ()).most_common()),
              "", "Approval: " + ", ".join(
                  f"{k} {v}" for k, v in Counter(a["approval_status"] for a in snap.get("ads") or ()).most_common()),
              "", "Negatives: " + (", ".join(f"{c} {n} {t.lower()}" for (c, t), n in (snap.get("negatives") or Counter()).items())
                                   or "none") + "; shared sets: "
              + (", ".join(sorted({f"{s['name']} ({s['type']}, {s['members']})" for s in snap.get("shared_sets") or ()})) or "none"),
              ""]
        L += ["Users: " + ("; ".join(f"{u['email']} {u['role']} (since {u['created']}"
                                      + (f", invited by {u['inviter']}" if u['inviter'] else "") + ")"
                                      for u in snap.get("users") or ()) or "none"), ""]
        prods = snap.get("products") or []
        L += [f"Merchant Center products: {len(prods)}, " + ", ".join(
            f"{k} {v}" for k, v in Counter(p["status"] for p in prods).most_common()), ""]

    has_tw = w.get("has_tw", True)
    if has_tw:
        L += ["## Spend: Google Ads vs Triple Whale (google-ads + youtube)", ""]
    for title, rows in (("Daily, last 30 days", reconcile(w["day_g"], w["day_t"], today=today)),
                        ("Monthly, last 12 months", reconcile(w["mon_g"], w["mon_t"], today=today))):
        if not has_tw:
            break
        fl = [r for r in rows if r["flag"]]
        L += [f"### {title}", "", f"{len(rows)} periods, **{len(fl)} flagged** (> 1% apart once settled).", "",
              "| period | Google | Triple Whale | diff | settled |", "|---|---:|---:|---:|---|"]
        L += [f"| {r['key']} | {r['google']:,.2f} | {r['tw']:,.2f} | {r['diff']:+,.2f} | "
              f"{'yes' if r['settled'] else 'no'} |" for r in (fl or rows[-7:])] + [""]

    tw_head = " TW last-click rev | TW triple rev |" if has_tw else ""
    L += ["## Conversions: Google vs GA4" + (" vs Triple Whale" if has_tw else "") + " vs Shopify (full months)", "",
          "GA4 = sessions in " + ", ".join(GA4_GOOGLE_CHANNELS) + " (Paid Search can include Bing). "
          + ("TW = google-ads + youtube, lifetime window. " if has_tw else "")
          + "Shopify = online orders (web + checkout_next).", "",
          "| month | spend | Google conv | Google rev | GA4 purch | GA4 rev |" + tw_head
          + " Shopify orders | Shopify sales | Google rev / GA4 |",
          "|---|---:|---:|---:|---:|---:|" + ("---:|---:|" if has_tw else "") + "---:|---:|---:|"]
    for m in w["measure"]:
        tw_cells = f" {_money(m['tw_lc'][1])} | {_money(m['tw_ta'][1])} |" if has_tw else ""
        L.append(f"| {m['month']} | {_money(m['spend'])} | {m['g_conv']:,.0f} | {_money(m['g_rev'])} | "
                 f"{m['ga_purch']:,.0f} | {_money(m['ga_rev'])} |{tw_cells} "
                 f"{m['shop_orders']:,} | {_money(m['shop_sales'])} | "
                 f"{_r(m['g_rev'] / m['ga_rev'] if m['ga_rev'] else None, '{:.2f}×')} |")
    L.append("")

    vs, ve = w.get("verify_window") or ("?", "?")
    L += [] if not has_tw else [f"## ROAS verified against Triple Whale ({vs} to {ve}, TW lifetime window)", "",
          "Same spend for both: Google ROAS = Google's conversion value / spend; TW ROAS = TW Pixel "
          "order revenue / spend, per model. New % = share of TW last-click orders from new customers.", "",
          "| campaign | spend | Google ROAS | TW last-click | TW first-click | TW triple | new % | Google / TW-LC |",
          "|---|---:|---:|---:|---:|---:|---:|---:|"]
    for r in (tw_verify(w.get("verify_google") or {}, w.get("verify_tw") or {}) if has_tw else []):
        if r["spend"] < 100:
            continue
        g = r["tw_roas"].get
        L.append(f"| {r['campaign']} | {_money(r['spend'])} | {r['google_roas']:.2f} | {_r(g('Last Click'))} | "
                 f"{_r(g('First Click'))} | {_r(g('Triple Attribution'))} | {_r(r['new_share'], '{:.0%}')} | "
                 f"{_r(r['ratio'], '{:.2f}x')} |")
    if has_tw:
        L.append("")

    L += ["## Spend by campaign type (last 30 days, warehouse)", "", "| type | spend | conv | revenue | ROAS |",
          "|---|---:|---:|---:|---:|"]
    L += [f"| {t} | {_money(s)} | {c or 0:,.0f} | {_money(r)} | {_r((r or 0) / s if s else None)} |"
          for t, s, c, r in w["channel_type_30"]] + [""]

    split = brand_split(w["terms"], brand_re)
    L += ["## Brand vs non-brand search terms (last 30 days)", "",
          (f"Brand regex `{brand_re.pattern}`." if brand_re else
           "No brand regex set (AUDIT_BRAND_REGEX / --brand-regex): every term counts as non-brand."), "", "| | spend | clicks | conv | revenue |", "|---|---:|---:|---:|---:|"]
    for k in ("brand", "non_brand"):
        s = split[k]
        L.append(f"| {k} | {_money(s.get('spend', 0))} | {s.get('clicks', 0):,.0f} | {s.get('conversions', 0):,.0f} "
                 f"| {_money(s.get('revenue', 0))} |")
    L.append("")

    for days in (30, 90):
        L += [f"## ROAS / CPA by campaign: last {days} vs prior {days} days (Google-attributed)", "",
              "| campaign | spend | Δ spend | ROAS | prior ROAS | CPA | prior CPA |", "|---|---:|---:|---:|---:|---:|---:|"]
        for r in trend(w["daily"], today, days):
            if not (r["cur"]["spend"] or r["prev"]["spend"]):
                continue
            ch = pct_change(r["cur"]["spend"], r["prev"]["spend"])
            L.append(f"| {r['campaign']} | {_money(r['cur']['spend'])} | {_r(ch, '{:+.0%}')} | "
                     f"{_r(r['cur']['roas'])} | {_r(r['prev']['roas'])} | {_money(r['cur']['cpa'])} | "
                     f"{_money(r['prev']['cpa'])} |")
        L.append("")
    return "\n".join(L)


def main(argv: list[str] | None = None) -> int:
    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env")
    ap = argparse.ArgumentParser(description="Read-only Google Ads audit.")
    ap.add_argument("--no-api", action="store_true", help="warehouse-only checks")
    ap.add_argument("--out", help="markdown path (default reports/google_ads_audit/<date>.md)")
    ap.add_argument("--brand-regex", default=DEFAULT_BRAND_REGEX,
                    help="brand terms, case-insensitive (default AUDIT_BRAND_REGEX; empty skips the split)")
    ap.add_argument("--allowed-domains", default=",".join(sorted(ALLOWED_DOMAINS)),
                    help="email domains allowed to hold Standard/Admin access "
                         "(default AUDIT_ALLOWED_DOMAINS; empty skips the check)")
    ap.add_argument("--campaign-prefix", default=CAMPAIGN_PREFIX,
                    help="your campaign naming prefix (default GOOGLE_ADS_CAMPAIGN_PREFIX)")
    ap.add_argument("--api-identity",
                    help="email of the Google user the API runs as; enables the access-role check")
    ap.add_argument("--min-waste", type=float, default=25.0,
                    help="list zero-conversion search terms with at least this 30-day spend")
    args = ap.parse_args(argv)
    today = date.today()
    brand_re = re.compile(args.brand_regex, re.I) if args.brand_regex else None

    conn = _connect_ro()
    try:
        w = _warehouse(conn, today, args.campaign_prefix)
    finally:
        conn.close()

    findings = warehouse_findings(w, today, brand_re, args.min_waste)
    snap = None
    if not args.no_api:
        try:
            snap = _api_snapshot()
        except Exception as e:
            findings.append(Finding("INFO", "Audit", "Google Ads API unavailable: API checks skipped",
                                    str(e).splitlines()[0][:200], "Check credentials (docs/google-ads.md).",
                                    "Analytics (warehouse)"))
    if snap:
        camps = snap.get("campaigns") or []
        findings += tracking_findings(snap.get("customer") or {}, camps, snap.get("ads") or [])
        findings += conversion_findings(snap.get("conversion_actions") or [], w["conv_actions_30"])
        findings += structure_findings(camps, snap.get("asset_groups") or [], snap.get("ads") or [],
                                       snap.get("products") or [], w["product_spend_30"], brand_re)
        findings += api_extra_findings(snap)
        findings += access_findings(snap.get("users") or [], args.api_identity,
                                    frozenset(d.strip().lower() for d in args.allowed_domains.split(",")
                                              if d.strip()),
                                    API_ROLES_OK)
        findings += hijack_findings(snap.get("conversion_actions") or [], w["short_lived"],
                                    args.campaign_prefix)

    report = render(today, findings, snap, w, brand_re)
    out = Path(args.out) if args.out else ROOT / "reports" / "google_ads_audit" / f"{today.isoformat()}.md"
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
