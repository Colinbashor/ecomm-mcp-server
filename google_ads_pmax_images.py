"""Upload image files as Google Ads image assets and link them to a Performance Max asset group.

WRITE-capable, dry-run by default: the whole batch (asset creates plus asset-group links)
goes through ONE GoogleAdsService.mutate call using temporary resource names, with
validate_only=True, so validation covers everything atomically and nothing is committed.
Pass --execute to commit.

Usage
  python google_ads_pmax_images.py list
  python google_ads_pmax_images.py add --asset-group-id 1000000000001 --dir creative/spring --pattern "*.jpg"
  python google_ads_pmax_images.py add --asset-group-id 1000000000001 --dir creative/spring --pattern "*.jpg" --execute
  python google_ads_pmax_images.py remove --asset-group-id 1000000000001 --asset 2000000000001:SQUARE_MARKETING_IMAGE

The image ratio picks the field: ~1.91:1 is MARKETING_IMAGE, 1:1 is SQUARE_MARKETING_IMAGE,
4:5 is PORTRAIT_MARKETING_IMAGE. Anything else is skipped with a message. Files over 5 MB are
skipped. Asset names are the file stem, so re-running with the same files fails on duplicate
names. PMax allows 20 images per asset group across the three fields combined, so `add`
refuses a batch that would pass the cap. `remove` only UNLINKS the asset from the group; it
stays in the account's asset library. See docs/google-ads.md.
"""
from __future__ import annotations

import argparse
import glob
import os
import struct
import sys

import google_ads_mutate as m

MAX_BYTES = 5 * 1024 * 1024
LIMIT = 20  # PMax max images per asset group, all three image fields combined
IMAGE_FIELDS = ("MARKETING_IMAGE", "SQUARE_MARKETING_IMAGE", "PORTRAIT_MARKETING_IMAGE")


def jpeg_size(data: bytes) -> tuple[int, int]:
    """(width, height) from a JPEG's first start-of-frame marker."""
    i = 2
    while i + 4 <= len(data):
        if data[i] != 0xFF:
            i += 1
            continue
        marker = data[i + 1]
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            h, w = struct.unpack(">HH", data[i + 5:i + 9])
            return w, h
        i += 2 + struct.unpack(">H", data[i + 2:i + 4])[0]
    raise ValueError("no JPEG size found")


def png_size(data: bytes) -> tuple[int, int]:
    """(width, height) from a PNG's IHDR chunk."""
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("not a PNG")
    w, h = struct.unpack(">II", data[16:24])
    return w, h


def classify(w: int, h: int) -> str | None:
    """Asset-group field for an image of this size, or None if it fits none."""
    if not w or not h:
        return None
    r = w / h
    if abs(r - 1.91) < 0.05 and w >= 600:
        return "MARKETING_IMAGE"
    if abs(r - 1.0) < 0.02 and w >= 300:
        return "SQUARE_MARKETING_IMAGE"
    if abs(r - 0.8) < 0.02 and w >= 480:
        return "PORTRAIT_MARKETING_IMAGE"
    return None


def plan_files(files: list[str]) -> tuple[list[tuple], list[str]]:
    """Read each file; return ([(path, data, w, h, field)], [skip messages])."""
    plan, skipped = [], []
    for f in files:
        name = os.path.basename(f)
        with open(f, "rb") as fh:
            data = fh.read()
        if len(data) > MAX_BYTES:
            skipped.append(f"SKIP {name}: over 5MB")
            continue
        try:
            w, h = png_size(data) if f.lower().endswith(".png") else jpeg_size(data)
        except (ValueError, struct.error) as ex:
            skipped.append(f"SKIP {name}: unreadable image ({ex})")
            continue
        field = classify(w, h)
        if not field:
            skipped.append(f"SKIP {name}: {w}x{h} is not 1.91:1, 1:1 or 4:5")
            continue
        plan.append((f, data, w, h, field))
    return plan, skipped


def over_cap(existing: dict[str, int], new: int) -> int:
    """How many images past the per-group cap this batch would go (0 if within)."""
    have = sum(existing.get(k, 0) for k in IMAGE_FIELDS)
    return max(0, have + new - LIMIT)


def _field_counts(ga, cid: str, asset_group_id) -> dict[str, int]:
    counts: dict[str, int] = {}
    q = (f"SELECT asset_group_asset.field_type FROM asset_group_asset "
         f"WHERE asset_group.id = {int(asset_group_id)} AND asset_group_asset.status != 'REMOVED'")
    for x in ga.search(customer_id=cid, query=q):
        k = x.asset_group_asset.field_type.name
        counts[k] = counts.get(k, 0) + 1
    return counts


def cmd_list(args) -> None:
    client = m._client()
    ga = client.get_service("GoogleAdsService")
    cid = m._customer_id()
    q = ("SELECT campaign.name, asset_group.id, asset_group.name, asset_group.status, "
         "asset_group.ad_strength FROM asset_group "
         "WHERE campaign.status != 'REMOVED' AND asset_group.status != 'REMOVED'")
    for r in ga.search(customer_id=cid, query=q):
        print(f"{r.asset_group.id} | {r.campaign.name} | {r.asset_group.name} | "
              f"{r.asset_group.status.name} | {r.asset_group.ad_strength.name}")
        counts = _field_counts(ga, cid, r.asset_group.id)
        print("      " + "  ".join(f"{k.split('_')[0]}:{counts.get(k, 0)}" for k in IMAGE_FIELDS)
              + f"  total {sum(counts.get(k, 0) for k in IMAGE_FIELDS)}/{LIMIT}")


def cmd_add(args) -> None:
    from google.ads.googleads.errors import GoogleAdsException

    client = m._client()
    ga = client.get_service("GoogleAdsService")
    cid = m._customer_id()
    agid = int(args.asset_group_id)

    existing = _field_counts(ga, cid, agid)
    if not existing and not list(ga.search(
            customer_id=cid, query=f"SELECT asset_group.id FROM asset_group WHERE asset_group.id = {agid}")):
        sys.exit(f"asset group {agid} not found")

    files = sorted(glob.glob(os.path.join(args.dir, args.pattern)))
    files = [f for f in files if f.lower().endswith((".jpg", ".jpeg", ".png"))]
    if not files:
        sys.exit("no image files matched")

    plan, skipped = plan_files(files)
    for line in skipped:
        print(line)
    have = sum(existing.get(k, 0) for k in IMAGE_FIELDS)
    print(f"images in asset group: {have} existing + {len(plan)} new = {have + len(plan)} (cap {LIMIT} total)")
    excess = over_cap(existing, len(plan))
    if excess:
        sys.exit(f"over the {LIMIT}-image cap by {excess}: remove existing images first or add fewer")
    if not plan:
        sys.exit("nothing to add")

    ops = []
    for i, (f, data, w, h, field) in enumerate(plan, start=1):
        temp = client.get_service("AssetService").asset_path(cid, str(-i))
        mo = client.get_type("MutateOperation")
        a = mo.asset_operation.create
        a.resource_name = temp
        a.name = os.path.splitext(os.path.basename(f))[0]
        a.image_asset.data = data
        ops.append(mo)
        mo2 = client.get_type("MutateOperation")
        link = mo2.asset_group_asset_operation.create
        link.asset_group = client.get_service("AssetGroupService").asset_group_path(cid, str(agid))
        link.asset = temp
        link.field_type = getattr(client.enums.AssetFieldTypeEnum, field)
        ops.append(mo2)
        print(f"  {os.path.basename(f)}  {w}x{h}  -> {field}")

    req = client.get_type("MutateGoogleAdsRequest")
    req.customer_id = cid
    req.mutate_operations.extend(ops)
    req.validate_only = not args.execute
    try:
        ga.mutate(request=req)
    except GoogleAdsException as ex:
        m._report_failure(ex)
    if args.execute:
        print(f"EXECUTED - created {len(plan)} image assets and linked them to asset group {agid}")
    else:
        print(f"VALIDATE_ONLY passed - {len(plan)} images would be created and linked to asset "
              f"group {agid}. Re-run with --execute to commit.")


def parse_asset_spec(spec: str) -> tuple[str, str]:
    """`ASSET_ID:FIELD_TYPE` -> (asset_id, field_type); rejects anything else."""
    asset_id, _, field = spec.partition(":")
    if not asset_id.isdigit() or field not in IMAGE_FIELDS:
        raise argparse.ArgumentTypeError(
            f"{spec!r}: expected ASSET_ID:FIELD with FIELD one of {', '.join(IMAGE_FIELDS)}")
    return asset_id, field


def cmd_remove(args) -> None:
    """Unlink image assets from the asset group (the asset stays in the library)."""
    from google.ads.googleads.errors import GoogleAdsException

    client = m._client()
    ga = client.get_service("GoogleAdsService")
    cid = m._customer_id()
    svc = client.get_service("AssetGroupAssetService")
    ops = []
    for asset_id, field in args.asset:
        mo = client.get_type("MutateOperation")
        mo.asset_group_asset_operation.remove = svc.asset_group_asset_path(
            cid, str(args.asset_group_id), asset_id, field)
        ops.append(mo)
        print(f"  unlink asset {asset_id} ({field}) from asset group {args.asset_group_id}")
    req = client.get_type("MutateGoogleAdsRequest")
    req.customer_id = cid
    req.mutate_operations.extend(ops)
    req.validate_only = not args.execute
    try:
        ga.mutate(request=req)
    except GoogleAdsException as ex:
        m._report_failure(ex)
    print(("EXECUTED - unlinked " if args.execute else "VALIDATE_ONLY passed - would unlink ")
          + f"{len(ops)} images" + ("" if args.execute else ". Re-run with --execute to commit."))


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("list")
    s.set_defaults(func=cmd_list)
    s = sub.add_parser("add")
    s.add_argument("--asset-group-id", required=True)
    s.add_argument("--dir", required=True)
    s.add_argument("--pattern", default="*")
    s.add_argument("--execute", action="store_true")
    s.set_defaults(func=cmd_add)
    s = sub.add_parser("remove")
    s.add_argument("--asset-group-id", required=True)
    s.add_argument("--asset", action="append", required=True, type=parse_asset_spec,
                   help="ASSET_ID:FIELD_TYPE, e.g. 2000000000001:SQUARE_MARKETING_IMAGE (repeatable)")
    s.add_argument("--execute", action="store_true")
    s.set_defaults(func=cmd_remove)
    return p


def main(argv: list[str] | None = None) -> None:
    a = build_parser().parse_args(argv)
    a.func(a)


if __name__ == "__main__":
    main()
