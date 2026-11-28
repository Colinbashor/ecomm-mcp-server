"""Create a new PAUSED catalog (Advantage+ catalog / ASC) ad by cloning an existing one's creative.

WRITE-capable, dry-run by default. Catalog template ads take their headline and products from
the product set; the only free text is the primary text
(`object_story_spec.template_data.message` plus `asset_feed_spec.bodies`). This copies the
source ad's whole creative (catalog, CTA, url_tags, Advantage+ creative settings, identity),
swaps the text, and creates a new ad in the destination ad set, PAUSED.

Dry run uses Meta's `execution_options=["validate_only"]` on /ads; `--execute` commits.
Activate the new ad separately (`meta_ads_mutate.py resume-ad`). An ad with the same name
already in the destination ad set is skipped, so re-runs never duplicate.

Usage
  python meta_asc_copy_ad.py --source-ad-id 1000000000001 --adset-id 1000000000002 \
      --name "Catalog - Voice test v1" --body "First primary text" --body "Second variant"
  python meta_asc_copy_ad.py ... --execute

The first --body is also the template message shown by default; up to 5 bodies. Needs
META_ACCESS_TOKEN and META_AD_ACCOUNT_ID. See docs/meta-ads.md.
"""
from __future__ import annotations

import argparse
import copy
import json
import os
import sys

import requests

import meta_ads_mutate as m

CREATIVE_FIELDS = ("object_story_spec,asset_feed_spec,degrees_of_freedom_spec,url_tags,"
                   "product_set_id,instagram_user_id")
MAX_BODIES = 5


def build_creative(source: dict, name: str, bodies: list[str]) -> dict:
    """New creative dict from a source catalog-ad creative, with replaced primary text.

    Raises ValueError if the source is not a catalog template ad."""
    if not source.get("product_set_id") or "template_data" not in source.get("object_story_spec", {}):
        raise ValueError("source ad is not a catalog template ad (no product_set_id/template_data)")
    oss = copy.deepcopy(source["object_story_spec"])
    oss["template_data"]["message"] = bodies[0]
    afs = copy.deepcopy(source.get("asset_feed_spec") or {})
    afs["bodies"] = [{"text": t} for t in bodies]
    creative = {
        "name": "{{product.name}} " + name,
        "object_story_spec": oss,
        "asset_feed_spec": afs,
        "product_set_id": source["product_set_id"],
    }
    for key in ("degrees_of_freedom_spec", "url_tags"):
        if source.get(key) is not None:
            creative[key] = source[key]
    return creative


def name_taken(existing_ads: list[dict], name: str) -> bool:
    """True if a live ad with this name is already in the ad set."""
    return any(x.get("name") == name and x.get("effective_status") not in ("DELETED", "ARCHIVED")
               for x in existing_ads)


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--source-ad-id", required=True)
    ap.add_argument("--adset-id", required=True)
    ap.add_argument("--name", required=True)
    ap.add_argument("--body", action="append", required=True, help="primary text variant (repeat up to 5)")
    ap.add_argument("--execute", action="store_true")
    a = ap.parse_args(argv)
    if len(a.body) > MAX_BODIES:
        sys.exit(f"max {MAX_BODIES} bodies")

    tok = m._token()
    src = requests.get(f"{m.BASE}/{a.source_ad_id}", params={
        "fields": f"name,adset_id,creative{{{CREATIVE_FIELDS}}}", "access_token": tok},
        timeout=m.REQUEST_TIMEOUT_SECONDS).json()
    if "error" in src:
        sys.exit(f"FAILED reading source ad: {src['error'].get('message')}")
    try:
        creative = build_creative(src["creative"], a.name, a.body)
    except (KeyError, ValueError) as ex:
        sys.exit(str(ex))

    existing = requests.get(f"{m.BASE}/{a.adset_id}/ads", params={
        "fields": "name,effective_status", "limit": 200, "access_token": tok},
        timeout=m.REQUEST_TIMEOUT_SECONDS).json().get("data", [])
    if name_taken(existing, a.name):
        sys.exit(f"ad named {a.name!r} already exists in ad set {a.adset_id}, skipping")

    account = os.environ["META_AD_ACCOUNT_ID"]
    account = account if account.startswith("act_") else "act_" + account
    payload = {"name": a.name, "adset_id": a.adset_id, "status": "PAUSED", "creative": json.dumps(creative)}
    print(f"  new ad {a.name!r} (PAUSED) in ad set {a.adset_id}, cloned from {a.source_ad_id}, "
          f"catalog {creative['product_set_id']}")
    for i, t in enumerate(a.body, 1):
        print(f"   body {i}: {t!r}")
    m._post(f"{account}/ads", payload, a.execute)


if __name__ == "__main__":
    main()
