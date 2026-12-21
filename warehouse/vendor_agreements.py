"""Your Amazon Vendor Central funding agreements, read from a LOCAL file.

The agreements (co-op, damage and freight allowances, Subscribe & Save
funding, cost support) are Amazon confidential under the vendor agreement, so
their terms live only in `vendor_agreements.json` at the repo root, which is
gitignored. `vendor_agreements.example.json` is the committed template with
placeholder values. Schema and how each kind maps to warehouse data:
docs/amazon-vendor-agreements.md.

Three kinds:
  accrual           a percent of a receipts basis, accrued and deducted
                    (rate_pct + basis)
  promo_funding     the vendor funds a promotion; Amazon invoices actual activity
                    (no rate)
  margin_guarantee  Amazon is guaranteed a net PPM on listed ASINs; the vendor pays
                    the shortfall (guaranteed_net_ppm_pct + asins)

Pure functions only: nothing here calls Amazon or writes the database. A
missing file is not an error for callers that can live without it
(`load(required=False)` returns []).
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

DEFAULT_PATH = Path(__file__).resolve().parent.parent / "vendor_agreements.json"
EXAMPLE_PATH = DEFAULT_PATH.with_name("vendor_agreements.example.json")

KINDS = ("accrual", "promo_funding", "margin_guarantee")
# The receipts bases name what Amazon's agreement text says the rate applies
# to. net_receipts_cost ~ the inventory report's net_received_inventory_cost
# (receipts at cost net of returns to vendor); total_receipts_cost is before
# returns. See the doc page for how good each proxy is.
BASES = {
    "accrual": ("net_receipts_cost", "total_receipts_cost"),
    "promo_funding": ("actual_promo_activity",),
    "margin_guarantee": ("net_ppm",),
}
CADENCES = ("monthly", "quarterly", "on_invoice")


@dataclass(frozen=True)
class Agreement:
    id: str
    kind: str
    title: str
    basis: str
    start: date
    end: date
    auto_renew: bool
    settlement: str
    cadence: str
    vendor_codes: tuple[str, ...]
    rate_pct: float | None = None
    guaranteed_net_ppm_pct: float | None = None
    dispute_window: str | None = None
    asins: tuple[str, ...] = ()
    product_groups: tuple[str, ...] = ()
    notes: str | None = None
    extra: dict = field(default_factory=dict)

    def covers(self, day: date) -> bool:
        """True if `day` falls in the written term, or in a later one-year
        renewal when the agreement auto-renews. Renewal is ASSUMED: nothing
        in the data says whether either side sent a non-renewal notice."""
        if day < self.start:
            return False
        if day <= self.end:
            return True
        return self.auto_renew

    def renewed_on(self, day: date) -> bool:
        """True when covers(day) relies on an assumed auto-renewal."""
        return self.auto_renew and day > self.end


def _parse(raw: dict, where: str) -> Agreement:
    def need(key):
        if raw.get(key) in (None, "", []):
            raise ValueError(f"{where}: missing '{key}'")
        return raw[key]

    kind = need("kind")
    if kind not in KINDS:
        raise ValueError(f"{where}: kind '{kind}' is not one of {', '.join(KINDS)}")
    basis = need("basis")
    if basis not in BASES[kind]:
        raise ValueError(f"{where}: basis '{basis}' is not valid for kind '{kind}' "
                         f"({', '.join(BASES[kind])})")
    cadence = need("cadence")
    if cadence not in CADENCES:
        raise ValueError(f"{where}: cadence '{cadence}' is not one of {', '.join(CADENCES)}")
    try:
        start, end = date.fromisoformat(need("start")), date.fromisoformat(need("end"))
    except ValueError as exc:
        raise ValueError(f"{where}: start/end must be YYYY-MM-DD ({exc})") from None
    if end < start:
        raise ValueError(f"{where}: end {end} is before start {start}")
    if not isinstance(raw.get("auto_renew"), bool):
        raise ValueError(f"{where}: 'auto_renew' must be true or false")

    rate = raw.get("rate_pct")
    ppm = raw.get("guaranteed_net_ppm_pct")
    asins = tuple(raw.get("asins") or ())
    if kind == "accrual":
        # Percent, not fraction: the agreements state rates as "N.N%".
        if not isinstance(rate, (int, float)) or not 0 < rate < 100:
            raise ValueError(f"{where}: accrual needs rate_pct as a percent (0-100)")
    elif rate is not None:
        raise ValueError(f"{where}: rate_pct only applies to kind 'accrual'")
    if kind == "margin_guarantee":
        if not isinstance(ppm, (int, float)) or not 0 < ppm < 100:
            raise ValueError(f"{where}: margin_guarantee needs guaranteed_net_ppm_pct (0-100)")
        if not asins:
            raise ValueError(f"{where}: margin_guarantee needs its qualifying 'asins'")
    known = {"id", "kind", "title", "basis", "start", "end", "auto_renew", "settlement",
             "cadence", "vendor_codes", "rate_pct", "guaranteed_net_ppm_pct",
             "dispute_window", "asins", "product_groups", "notes"}
    return Agreement(
        id=str(need("id")), kind=kind, title=need("title"), basis=basis,
        start=start, end=end, auto_renew=raw["auto_renew"],
        settlement=need("settlement"), cadence=cadence,
        vendor_codes=tuple(need("vendor_codes")),
        rate_pct=float(rate) if rate is not None else None,
        guaranteed_net_ppm_pct=float(ppm) if ppm is not None else None,
        dispute_window=raw.get("dispute_window"), asins=asins,
        product_groups=tuple(raw.get("product_groups") or ()), notes=raw.get("notes"),
        extra={k: v for k, v in raw.items() if k not in known},
    )


def parse(doc: dict, source: str = "vendor_agreements") -> list[Agreement]:
    items = doc.get("agreements")
    if not isinstance(items, list):
        raise ValueError(f"{source}: top-level 'agreements' must be a list")
    out = [_parse(raw, f"{source} agreements[{i}]") for i, raw in enumerate(items)]
    ids = [a.id for a in out]
    dupes = sorted({i for i in ids if ids.count(i) > 1})
    if dupes:
        raise ValueError(f"{source}: duplicate agreement id(s) {', '.join(dupes)}")
    return out


def load(path: Path | str | None = None, *, required: bool = True) -> list[Agreement]:
    p = Path(path) if path else DEFAULT_PATH
    if not p.exists():
        if required:
            raise FileNotFoundError(
                f"{p} not found. Copy vendor_agreements.example.json to "
                "vendor_agreements.json and fill in the real terms (it is gitignored).")
        return []
    with p.open(encoding="utf-8") as fh:
        return parse(json.load(fh), p.name)


def active_on(agreements: list[Agreement], day: date,
              vendor_code: str | None = None) -> list[Agreement]:
    return [a for a in agreements if a.covers(day)
            and (vendor_code is None or vendor_code in a.vendor_codes)]


def accrual_pct(agreements: list[Agreement], day: date, basis: str,
                vendor_code: str | None = None) -> float:
    """Sum of accrual rates (percent) on one basis that cover `day`.
    E.g. net_receipts_cost on a day covered by a co-op and a damage allowance:
    their two rates added."""
    return round(sum(a.rate_pct or 0.0 for a in active_on(agreements, day, vendor_code)
                     if a.kind == "accrual" and a.basis == basis), 4)
