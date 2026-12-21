r"""
Amazon Ads account structure + Amazon's own recommendations -> daily snapshots.  READ-ONLY.

The Ads API only ever returns the CURRENT state of the account: today's bids,
budgets, states, negatives. History of that state exists only because a run
stored it, so every table here is a snapshot keyed on `snapshot_date` (UTC
date of the run). Never delete these rows; a skipped day is lost for good.

  amazon_ads_campaigns_snapshot    SP/SB/SD campaigns: state, budget, bidding strategy,
                                   placement adjustments, portfolio
  amazon_ads_ad_groups_snapshot    SP/SB/SD ad groups: state, default bid
  amazon_ads_targets_snapshot      SP keywords + targets, SB keywords, SD targets: bid,
                                   match type / expression, state
  amazon_ads_negatives_snapshot    SP ad-group + campaign negative keywords and
                                   negative targets, SB negative keywords, SD negative targets
  amazon_ads_portfolios_snapshot   portfolios and their budget caps
  amazon_ads_budget_rules_snapshot SP budget rules (empty when the account uses none)
  amazon_ads_budget_recs_snapshot  Amazon's suggested daily budget per enabled SP campaign,
                                   with % of time in budget and estimated missed sales
  amazon_ads_bid_recs_snapshot     Amazon's suggested bid (low / median / high) per enabled SP
                                   keyword or target

Every call is a list/get, or one of the two recommendation reads
(`POST /sp/campaigns/budgetRecommendations`, `POST /sp/targets/bid/recommendations`),
which compute suggestions and change nothing. Enabled and paused entities are
snapshotted; archived children are left out (they can't change any more), but
every campaign, archived included, is kept so ids always resolve.

USAGE:
  python amazon_ads_structure_sync.py --probe        # token + one list call; writes nothing
  python amazon_ads_structure_sync.py                # today's snapshot, everything
  python amazon_ads_structure_sync.py --only structure
  python amazon_ads_structure_sync.py --only budget_recs,bid_recs
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv

from warehouse import db as warehouse_db
from warehouse import net
from warehouse.connectors.amazon_ads import REGION_HOSTS, _access_token

load_dotenv()
DB = Path(os.environ.get("WAREHOUSE_DB", Path(__file__).resolve().parent / "warehouse.db"))
PLATFORM = "amazon_ads_structure"
REQUIRED_ENV = ("AMAZON_ADS_CLIENT_ID", "AMAZON_ADS_CLIENT_SECRET",
                "AMAZON_ADS_REFRESH_TOKEN", "AMAZON_ADS_PROFILE_ID")
PARTS = ("structure", "budget_recs", "bid_recs")
LIVE = ["ENABLED", "PAUSED"]

_SNAP = "account_id TEXT NOT NULL, snapshot_date TEXT NOT NULL"
DDL = f"""
CREATE TABLE IF NOT EXISTS amazon_ads_campaigns_snapshot (
    {_SNAP}, ad_product TEXT NOT NULL, campaign_id TEXT NOT NULL,
    name TEXT, state TEXT, targeting_type TEXT, budget REAL, budget_type TEXT,
    bidding_strategy TEXT, top_of_search_pct REAL, rest_of_search_pct REAL,
    product_page_pct REAL, portfolio_id TEXT, start_date TEXT, end_date TEXT,
    raw_json TEXT, synced_at TEXT NOT NULL,
    PRIMARY KEY (account_id, snapshot_date, ad_product, campaign_id));
CREATE TABLE IF NOT EXISTS amazon_ads_ad_groups_snapshot (
    {_SNAP}, ad_product TEXT NOT NULL, ad_group_id TEXT NOT NULL, campaign_id TEXT,
    name TEXT, state TEXT, default_bid REAL, raw_json TEXT, synced_at TEXT NOT NULL,
    PRIMARY KEY (account_id, snapshot_date, ad_product, ad_group_id));
CREATE TABLE IF NOT EXISTS amazon_ads_targets_snapshot (
    {_SNAP}, ad_product TEXT NOT NULL, kind TEXT NOT NULL, target_id TEXT NOT NULL,
    campaign_id TEXT, ad_group_id TEXT, text TEXT, match_type TEXT, state TEXT,
    bid REAL, raw_json TEXT, synced_at TEXT NOT NULL,
    PRIMARY KEY (account_id, snapshot_date, ad_product, kind, target_id));
CREATE TABLE IF NOT EXISTS amazon_ads_negatives_snapshot (
    {_SNAP}, ad_product TEXT NOT NULL, level TEXT NOT NULL, kind TEXT NOT NULL,
    negative_id TEXT NOT NULL, campaign_id TEXT, ad_group_id TEXT, text TEXT,
    match_type TEXT, state TEXT, synced_at TEXT NOT NULL,
    PRIMARY KEY (account_id, snapshot_date, ad_product, level, kind, negative_id));
CREATE TABLE IF NOT EXISTS amazon_ads_portfolios_snapshot (
    {_SNAP}, portfolio_id TEXT NOT NULL, name TEXT, state TEXT, budget_policy TEXT,
    budget_amount REAL, in_budget INTEGER, raw_json TEXT, synced_at TEXT NOT NULL,
    PRIMARY KEY (account_id, snapshot_date, portfolio_id));
CREATE TABLE IF NOT EXISTS amazon_ads_budget_rules_snapshot (
    {_SNAP}, rule_id TEXT NOT NULL, raw_json TEXT, synced_at TEXT NOT NULL,
    PRIMARY KEY (account_id, snapshot_date, rule_id));
CREATE TABLE IF NOT EXISTS amazon_ads_budget_recs_snapshot (
    {_SNAP}, campaign_id TEXT NOT NULL, suggested_budget REAL,
    window_start TEXT, window_end TEXT, pct_time_in_budget REAL,
    missed_impressions_lower INTEGER, missed_impressions_upper INTEGER,
    missed_clicks_lower INTEGER, missed_clicks_upper INTEGER,
    missed_sales_lower REAL, missed_sales_upper REAL, raw_json TEXT, synced_at TEXT NOT NULL,
    PRIMARY KEY (account_id, snapshot_date, campaign_id));
CREATE TABLE IF NOT EXISTS amazon_ads_bid_recs_snapshot (
    {_SNAP}, campaign_id TEXT NOT NULL, ad_group_id TEXT NOT NULL,
    expression_type TEXT NOT NULL, expression_value TEXT NOT NULL DEFAULT '',
    theme TEXT NOT NULL, suggested_low REAL, suggested_median REAL, suggested_high REAL,
    current_bid REAL, synced_at TEXT NOT NULL,
    PRIMARY KEY (account_id, snapshot_date, campaign_id, ad_group_id, expression_type,
                 expression_value, theme));
"""

COLS = {
    "amazon_ads_campaigns_snapshot": ["account_id", "snapshot_date", "ad_product", "campaign_id", "name",
        "state", "targeting_type", "budget", "budget_type", "bidding_strategy", "top_of_search_pct",
        "rest_of_search_pct", "product_page_pct", "portfolio_id", "start_date", "end_date",
        "raw_json", "synced_at"],
    "amazon_ads_ad_groups_snapshot": ["account_id", "snapshot_date", "ad_product", "ad_group_id",
        "campaign_id", "name", "state", "default_bid", "raw_json", "synced_at"],
    "amazon_ads_targets_snapshot": ["account_id", "snapshot_date", "ad_product", "kind", "target_id",
        "campaign_id", "ad_group_id", "text", "match_type", "state", "bid", "raw_json", "synced_at"],
    "amazon_ads_negatives_snapshot": ["account_id", "snapshot_date", "ad_product", "level", "kind",
        "negative_id", "campaign_id", "ad_group_id", "text", "match_type", "state", "synced_at"],
    "amazon_ads_portfolios_snapshot": ["account_id", "snapshot_date", "portfolio_id", "name", "state",
        "budget_policy", "budget_amount", "in_budget", "raw_json", "synced_at"],
    "amazon_ads_budget_rules_snapshot": ["account_id", "snapshot_date", "rule_id", "raw_json", "synced_at"],
    "amazon_ads_budget_recs_snapshot": ["account_id", "snapshot_date", "campaign_id", "suggested_budget",
        "window_start", "window_end", "pct_time_in_budget", "missed_impressions_lower",
        "missed_impressions_upper", "missed_clicks_lower", "missed_clicks_upper",
        "missed_sales_lower", "missed_sales_upper", "raw_json", "synced_at"],
    "amazon_ads_bid_recs_snapshot": ["account_id", "snapshot_date", "campaign_id", "ad_group_id",
        "expression_type", "expression_value", "theme", "suggested_low", "suggested_median",
        "suggested_high", "current_bid", "synced_at"],
}


def insert_sql(table: str) -> str:
    cols = COLS[table]
    return f"INSERT OR REPLACE INTO {table} ({', '.join(cols)}) VALUES ({','.join('?' * len(cols))})"


def _f(v):
    try:
        return None if v in (None, "") else float(v)
    except (TypeError, ValueError):
        return None


def _s(v):
    return None if v is None else str(v)


def _up(v):
    return None if v is None else str(v).upper()


def _j(d) -> str:
    return json.dumps(d, sort_keys=True, separators=(",", ":"))


# ---- row builders (pure; tested) ---------------------------------------------

_SP_PLACEMENT = {"PLACEMENT_TOP": "tos", "PLACEMENT_REST_OF_SEARCH": "ros", "PLACEMENT_PRODUCT_PAGE": "pp"}
# SB v4 bidAdjustmentsByPlacement uses its own names (verified 2026-12-21).
_SB_PLACEMENT = {"TOP_OF_SEARCH": "tos", "HOME": "ros", "OTHER": "ros", "DETAIL_PAGE": "pp"}


def campaign_row(ad_product: str, c: dict, acct: str, snap: str, stamp: str) -> tuple:
    adj = {"tos": None, "ros": None, "pp": None}
    if ad_product == "SP":
        dyn = c.get("dynamicBidding") or {}
        strategy = dyn.get("strategy")
        adj = {"tos": 0.0, "ros": 0.0, "pp": 0.0}  # absent from placementBidding = 0 %
        for pb in dyn.get("placementBidding") or []:
            k = _SP_PLACEMENT.get(pb.get("placement"))
            if k:
                adj[k] = float(pb.get("percentage") or 0)
        b = c.get("budget") or {}
        budget, btype = _f(b.get("budget")), b.get("budgetType")
        ttype = c.get("targetingType")
    elif ad_product == "SB":
        bid = c.get("bidding") or {}
        strategy = bid.get("bidOptimizationStrategy") or (
            "AUTO" if bid.get("bidOptimization") else "MANUAL")
        for pb in bid.get("bidAdjustmentsByPlacement") or []:
            k = _SB_PLACEMENT.get(pb.get("placement"))
            if k and adj[k] is None:
                adj[k] = float(pb.get("percentage") or 0)
        budget, btype = _f(c.get("budget")), c.get("budgetType")
        ttype = c.get("goal")
    else:  # SD v3 (lower-case values; normalized to upper)
        strategy = c.get("costType")
        budget, btype = _f(c.get("budget")), c.get("budgetType")
        ttype = c.get("tactic")
    return (acct, snap, ad_product, _s(c.get("campaignId")), c.get("name"), _up(c.get("state")),
            _up(ttype), budget, _up(btype), _up(strategy), adj["tos"], adj["ros"], adj["pp"],
            _s(c.get("portfolioId")), _s(c.get("startDate")), _s(c.get("endDate")), _j(c), stamp)


def ad_group_row(ad_product: str, g: dict, acct: str, snap: str, stamp: str) -> tuple:
    return (acct, snap, ad_product, _s(g.get("adGroupId")), _s(g.get("campaignId")), g.get("name"),
            _up(g.get("state")), _f(g.get("defaultBid")), _j(g), stamp)


def _expr_text(expr) -> str | None:
    if not expr:
        return None
    return "; ".join(f"{e.get('type')}={e.get('value')}" if e.get("value") is not None
                     else str(e.get("type")) for e in expr)


def target_row(ad_product: str, kind: str, t: dict, acct: str, snap: str, stamp: str) -> tuple:
    if kind == "keyword":
        tid, text, mt = t.get("keywordId"), t.get("keywordText"), t.get("matchType")
    else:
        tid, text, mt = t.get("targetId"), _expr_text(t.get("resolvedExpression") or t.get("expression")), \
            t.get("expressionType")
    return (acct, snap, ad_product, kind, _s(tid), _s(t.get("campaignId")), _s(t.get("adGroupId")),
            text, _up(mt), _up(t.get("state")), _f(t.get("bid")), _j(t), stamp)


def negative_row(ad_product: str, level: str, kind: str, n: dict, acct: str, snap: str,
                 stamp: str) -> tuple:
    if kind == "keyword":
        nid, text, mt = n.get("keywordId"), n.get("keywordText"), n.get("matchType")
    else:
        nid, text, mt = n.get("targetId"), _expr_text(n.get("resolvedExpression") or n.get("expression")), None
    return (acct, snap, ad_product, level, kind, _s(nid), _s(n.get("campaignId")),
            _s(n.get("adGroupId")), text, _up(mt), _up(n.get("state")), stamp)


def portfolio_row(p: dict, acct: str, snap: str, stamp: str) -> tuple:
    b = p.get("budget") or {}
    return (acct, snap, _s(p.get("portfolioId")), p.get("name"), _up(p.get("state")),
            b.get("policy"), _f(b.get("amount")),
            None if p.get("inBudget") is None else int(bool(p.get("inBudget"))), _j(p), stamp)


def budget_rec_row(r: dict, acct: str, snap: str, stamp: str) -> tuple:
    m = r.get("sevenDaysMissedOpportunities") or {}
    pct = _f(m.get("percentTimeInBudget"))
    return (acct, snap, _s(r.get("campaignId")), _f(r.get("suggestedBudget")),
            _s(m.get("startDate")), _s(m.get("endDate")),
            # API returns a fraction (1.00 = all week); stored as a fraction.
            pct, m.get("estimatedMissedImpressionsLower"), m.get("estimatedMissedImpressionsUpper"),
            m.get("estimatedMissedClicksLower"), m.get("estimatedMissedClicksUpper"),
            _f(m.get("estimatedMissedSalesLower")), _f(m.get("estimatedMissedSalesUpper")), _j(r), stamp)


# Auto-target expression types -> the bid-recommendation API's names.
_AUTO_REC = {"QUERY_HIGH_REL_MATCHES": "CLOSE_MATCH", "QUERY_BROAD_REL_MATCHES": "LOOSE_MATCH",
             "ASIN_SUBSTITUTE_RELATED": "SUBSTITUTES", "ASIN_ACCESSORY_RELATED": "COMPLEMENTS"}
_KW_REC = {"EXACT": "KEYWORD_EXACT_MATCH", "PHRASE": "KEYWORD_PHRASE_MATCH", "BROAD": "KEYWORD_BROAD_MATCH"}
_PAT_REC = {"ASIN_SAME_AS": "PAT_ASIN", "ASIN_CATEGORY_SAME_AS": "PAT_CATEGORY"}


def rec_expression(kind: str, t: dict) -> dict | None:
    """One enabled SP keyword/target -> a bid-recommendation targeting expression,
    or None when the API has no equivalent (refinements, brand targets...)."""
    if kind == "keyword":
        mt = _KW_REC.get(str(t.get("matchType")).upper())
        text = t.get("keywordText")
        if not mt or not text or text.startswith("(_targeting"):
            return None
        return {"type": mt, "value": text}
    expr = t.get("expression") or []
    if len(expr) != 1:
        return None
    e = expr[0]
    if e.get("type") in _AUTO_REC:
        return {"type": _AUTO_REC[e["type"]]}
    if e.get("type") in _PAT_REC and e.get("value"):
        return {"type": _PAT_REC[e["type"]], "value": e["value"]}
    return None


def bid_rec_rows(resp: dict, campaign_id: str, ad_group_id: str, current: dict, acct: str,
                 snap: str, stamp: str) -> list[tuple]:
    out = []
    for theme in resp.get("bidRecommendations") or []:
        for item in theme.get("bidRecommendationsForTargetingExpressions") or []:
            te = item.get("targetingExpression") or {}
            vals = sorted(_f(v.get("suggestedBid")) for v in (item.get("bidValues") or [])
                          if _f(v.get("suggestedBid")) is not None)
            low, med, high = (vals + [None, None, None])[:3] if len(vals) != 3 else vals
            key = (te.get("type"), te.get("value") or "")
            out.append((acct, snap, campaign_id, ad_group_id, str(te.get("type")), te.get("value") or "",
                        str(theme.get("theme")), low, med, high, current.get(key), stamp))
    return out


# ---- API ------------------------------------------------------------------------

class AdsClient:
    def __init__(self, host: str, acct: str, request=None, sleep=time.sleep):
        self.host, self.acct, self.sleep = host, acct, sleep
        self._request = request or (lambda m, url, **kw: net.request(m, url, timeout=60, **kw))
        self.token = None

    def headers(self, ct: str | None = None) -> dict:
        if not self.token:
            self.token = _access_token()
        h = {"Authorization": f"Bearer {self.token}",
             "Amazon-Advertising-API-ClientId": os.environ["AMAZON_ADS_CLIENT_ID"],
             "Amazon-Advertising-API-Scope": self.acct}
        if ct:
            h["Content-Type"] = h["Accept"] = ct
        return h

    def call(self, method: str, path: str, body=None, ct=None, params=None):
        for attempt in range(8):
            r = self._request(method, f"{self.host}{path}", headers=self.headers(ct), json=body,
                              params=params)
            if r.status_code == 401:
                self.token = None
                continue
            if r.status_code == 429 or r.status_code >= 500:
                self.sleep(min(60, 5 * (attempt + 1)))
                continue
            if r.status_code not in (200, 207):
                raise RuntimeError(f"{method} {path} {r.status_code}: {r.text[:200]}")
            return r.json()
        raise RuntimeError(f"{method} {path}: throttled after retries")

    def list_v3(self, path: str, key: str, ct: str, states: list[str] | None = None) -> list[dict]:
        out, token = [], None
        while True:
            body: dict = {"maxResults": 500 if "sb/v4" not in path else 100}
            if states:
                body["stateFilter"] = {"include": states}
            if token:
                body["nextToken"] = token
            j = self.call("POST", path, body, ct)
            out += j.get(key) or []
            token = j.get("nextToken")
            if not token:
                return out

    def list_get(self, path: str, states: str | None = None) -> list[dict]:
        """SB v3 / SD GET lists paged by startIndex/count."""
        out, start = [], 0
        while True:
            params = {"startIndex": start, "count": 100}
            if states:
                params["stateFilter"] = states
            j = self.call("GET", path, params=params)
            out += j
            if len(j) < 100:
                return out
            start += 100


SP = {
    "campaigns": ("/sp/campaigns/list", "campaigns", "application/vnd.spCampaign.v3+json"),
    "adGroups": ("/sp/adGroups/list", "adGroups", "application/vnd.spAdGroup.v3+json"),
    "keywords": ("/sp/keywords/list", "keywords", "application/vnd.spKeyword.v3+json"),
    "targets": ("/sp/targets/list", "targetingClauses", "application/vnd.spTargetingClause.v3+json"),
    "negKw": ("/sp/negativeKeywords/list", "negativeKeywords", "application/vnd.spNegativeKeyword.v3+json"),
    "campNegKw": ("/sp/campaignNegativeKeywords/list", "campaignNegativeKeywords",
                  "application/vnd.spCampaignNegativeKeyword.v3+json"),
    "negT": ("/sp/negativeTargets/list", "negativeTargetingClauses",
             "application/vnd.spNegativeTargetingClause.v3+json"),
    "campNegT": ("/sp/campaignNegativeTargets/list", "campaignNegativeTargetingClauses",
                 "application/vnd.spCampaignNegativeTargetingClause.v3+json"),
}


def snapshot_structure(conn, api: AdsClient, acct: str, snap: str, stamp: str) -> tuple[int, list[str]]:
    rows: dict[str, list] = {t: [] for t in COLS}
    fails: list[str] = []

    def grab(label, fn):
        try:
            return fn()
        except Exception as e:  # noqa: BLE001 — one surface must not end the snapshot
            fails.append(f"{label}: {str(e)[:120]}")
            print(f"    {label} FAILED: {str(e)[:120]}", flush=True)
            return None

    def add(table, items, build):
        for it in items or []:
            rows[table].append(build(it))

    sp = {k: grab(f"sp {k}", lambda p=p, k=k: api.list_v3(p[0], p[1], p[2], None if k == "campaigns" else LIVE))
          for k, p in SP.items()}
    add("amazon_ads_campaigns_snapshot", sp["campaigns"], lambda c: campaign_row("SP", c, acct, snap, stamp))
    add("amazon_ads_ad_groups_snapshot", sp["adGroups"], lambda g: ad_group_row("SP", g, acct, snap, stamp))
    add("amazon_ads_targets_snapshot", sp["keywords"], lambda t: target_row("SP", "keyword", t, acct, snap, stamp))
    add("amazon_ads_targets_snapshot", sp["targets"], lambda t: target_row("SP", "target", t, acct, snap, stamp))
    add("amazon_ads_negatives_snapshot", sp["negKw"], lambda n: negative_row("SP", "ad_group", "keyword", n, acct, snap, stamp))
    add("amazon_ads_negatives_snapshot", sp["campNegKw"], lambda n: negative_row("SP", "campaign", "keyword", n, acct, snap, stamp))
    add("amazon_ads_negatives_snapshot", sp["negT"], lambda n: negative_row("SP", "ad_group", "target", n, acct, snap, stamp))
    add("amazon_ads_negatives_snapshot", sp["campNegT"], lambda n: negative_row("SP", "campaign", "target", n, acct, snap, stamp))

    sb_c = grab("sb campaigns", lambda: api.list_v3("/sb/v4/campaigns/list", "campaigns",
                                                    "application/vnd.sbcampaignresource.v4+json"))
    sb_g = grab("sb adGroups", lambda: api.list_v3("/sb/v4/adGroups/list", "adGroups",
                                                   "application/vnd.sbadgroupresource.v4+json", LIVE))
    sb_k = grab("sb keywords", lambda: api.list_get("/sb/keywords", "enabled,paused"))
    # SB negatives have no paused state: "enabled,paused" is a 400 (verified 2026-12-21).
    sb_n = grab("sb negativeKeywords", lambda: api.list_get("/sb/negativeKeywords", "enabled"))
    add("amazon_ads_campaigns_snapshot", sb_c, lambda c: campaign_row("SB", c, acct, snap, stamp))
    add("amazon_ads_ad_groups_snapshot", sb_g, lambda g: ad_group_row("SB", g, acct, snap, stamp))
    add("amazon_ads_targets_snapshot", sb_k, lambda t: target_row("SB", "keyword", t, acct, snap, stamp))
    add("amazon_ads_negatives_snapshot", sb_n, lambda n: negative_row("SB", "ad_group", "keyword", n, acct, snap, stamp))

    sd_c = grab("sd campaigns", lambda: api.list_get("/sd/campaigns"))
    sd_g = grab("sd adGroups", lambda: api.list_get("/sd/adGroups", "enabled,paused"))
    sd_t = grab("sd targets", lambda: api.list_get("/sd/targets", "enabled,paused"))
    sd_n = grab("sd negativeTargets", lambda: api.list_get("/sd/negativeTargets", "enabled,paused"))
    add("amazon_ads_campaigns_snapshot", sd_c, lambda c: campaign_row("SD", c, acct, snap, stamp))
    add("amazon_ads_ad_groups_snapshot", sd_g, lambda g: ad_group_row("SD", g, acct, snap, stamp))
    add("amazon_ads_targets_snapshot", sd_t, lambda t: target_row("SD", "target", t, acct, snap, stamp))
    add("amazon_ads_negatives_snapshot", sd_n, lambda n: negative_row("SD", "ad_group", "target", n, acct, snap, stamp))

    pf = grab("portfolios", lambda: api.list_v3("/portfolios/list", "portfolios", "application/vnd.spPortfolio.v3+json"))
    add("amazon_ads_portfolios_snapshot", pf, lambda p: portfolio_row(p, acct, snap, stamp))
    br = grab("budget rules", lambda: api.call("GET", "/sp/budgetRules", params={"pageSize": 30}))
    for r in (br or {}).get("budgetRulesForAdvertiserResponse") or []:
        rows["amazon_ads_budget_rules_snapshot"].append(
            (acct, snap, str(r.get("ruleId") or r.get("ruleDetails", {}).get("name")), _j(r), stamp))

    with conn:
        for t, rs in rows.items():
            if rs:
                conn.executemany(insert_sql(t), rs)
    n = sum(len(v) for v in rows.values())
    print(f"    structure: {n} rows ({', '.join(f'{t.split('_')[2]}={len(v)}' for t, v in rows.items() if v)})",
          flush=True)
    return n, fails


def _latest(conn, sql: str, snap: str):
    return conn.execute(sql, (snap,)).fetchall()


def snapshot_budget_recs(conn, api: AdsClient, acct: str, snap: str, stamp: str) -> tuple[int, list[str]]:
    ids = [r[0] for r in _latest(conn, """SELECT campaign_id FROM amazon_ads_campaigns_snapshot
             WHERE ad_product='SP' AND state='ENABLED' AND snapshot_date=?""", snap)]
    rows, fails = [], []
    ct = "application/vnd.budgetrecommendation.v3+json"
    for i in range(0, len(ids), 100):
        try:
            j = api.call("POST", "/sp/campaigns/budgetRecommendations", {"campaignIds": ids[i:i + 100]}, ct)
        except Exception as e:  # noqa: BLE001
            fails.append(f"budget recs: {str(e)[:120]}")
            continue
        rows += [budget_rec_row(r, acct, snap, stamp) for r in j.get("budgetRecommendationsSuccessResults") or []]
    with conn:
        conn.executemany(insert_sql("amazon_ads_budget_recs_snapshot"), rows)
    print(f"    budget recs: {len(rows)} of {len(ids)} enabled SP campaigns", flush=True)
    return len(rows), fails


def snapshot_bid_recs(conn, api: AdsClient, acct: str, snap: str, stamp: str) -> tuple[int, list[str]]:
    """Per enabled ad group in an enabled SP campaign, up to 100 expressions a call."""
    live = {r[0] for r in _latest(conn, """SELECT campaign_id FROM amazon_ads_campaigns_snapshot
             WHERE ad_product='SP' AND state='ENABLED' AND snapshot_date=?""", snap)}
    groups: dict[tuple, list] = {}
    for kind, raw in _latest(conn, """SELECT kind, raw_json FROM amazon_ads_targets_snapshot
             WHERE ad_product='SP' AND state='ENABLED' AND snapshot_date=?""", snap):
        t = json.loads(raw)
        if str(t.get("campaignId")) not in live:
            continue
        e = rec_expression(kind, t)
        if e:
            groups.setdefault((str(t["campaignId"]), str(t["adGroupId"])), []).append((e, _f(t.get("bid"))))
    rows, fails = [], []
    ct = "application/vnd.spthemebasedbidrecommendation.v5+json"
    for (cid, gid), items in groups.items():
        for i in range(0, len(items), 100):
            chunk = items[i:i + 100]
            current = {(e["type"], e.get("value") or ""): bid for e, bid in chunk}
            body = {"campaignId": cid, "adGroupId": gid, "recommendationType": "BIDS_FOR_EXISTING_AD_GROUP",
                    "targetingExpressions": [e for e, _b in chunk]}
            try:
                j = api.call("POST", "/sp/targets/bid/recommendations", body, ct)
            except Exception as e:  # noqa: BLE001
                fails.append(f"bid recs {gid}: {str(e)[:100]}")
                continue
            rows += bid_rec_rows(j, cid, gid, current, acct, snap, stamp)
    with conn:
        conn.executemany(insert_sql("amazon_ads_bid_recs_snapshot"), rows)
    print(f"    bid recs: {len(rows)} expressions across {len(groups)} ad groups", flush=True)
    return len(rows), fails


def ensure_schema(conn) -> None:
    conn.executescript(DDL)
    conn.commit()


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--only", help=f"comma list of {', '.join(PARTS)} (default: all)")
    p.add_argument("--probe", action="store_true", help="token + one list call; writes nothing")
    args = p.parse_args(argv)
    missing = [k for k in REQUIRED_ENV if not os.environ.get(k)]
    if missing:
        print(f"amazon_ads_structure_sync: missing env var(s): {', '.join(missing)}", file=sys.stderr)
        return 1
    parts = [x.strip() for x in args.only.split(",")] if args.only else list(PARTS)
    bad = [x for x in parts if x not in PARTS]
    if bad:
        p.error(f"unknown --only part(s): {bad}")
    acct = os.environ["AMAZON_ADS_PROFILE_ID"]
    api = AdsClient(REGION_HOSTS[os.environ.get("AMAZON_ADS_REGION", "NA")], acct)
    if args.probe:
        j = api.call("POST", "/portfolios/list", {"maxResults": 10}, "application/vnd.spPortfolio.v3+json")
        print(f"probe ok: {len(j.get('portfolios') or [])} portfolios visible")
        return 0

    warehouse_db.init_db()
    started = warehouse_db.now()
    snap = datetime.now(timezone.utc).date().isoformat()
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    conn = sqlite3.connect(DB, timeout=warehouse_db.BUSY_TIMEOUT_SECONDS)
    ensure_schema(conn)
    total, fails = 0, []
    try:
        for part, fn in (("structure", snapshot_structure), ("budget_recs", snapshot_budget_recs),
                         ("bid_recs", snapshot_bid_recs)):
            if part in parts:
                n, f = fn(conn, api, acct, snap, stamp)
                total += n
                fails += f
    except Exception as e:  # noqa: BLE001
        warehouse_db.log_sync(PLATFORM, started, total, "error", str(e)[:300])
        conn.close()
        raise
    conn.close()
    status = "ok" if not fails and total else ("error" if total == 0 else "degraded")
    msg = f"snapshot {snap}: {total} rows ({','.join(parts)})"
    if fails:
        msg = f"PARTIAL {len(fails)} failed: " + "; ".join(fails[:5]) + " | " + msg
    warehouse_db.log_sync(PLATFORM, started, total, status, msg)
    print(f"Amazon ads structure: {msg}")
    return 1 if status == "error" else 0


if __name__ == "__main__":
    raise SystemExit(main())
