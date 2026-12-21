r"""
Amazon Vendor Central demand forecast -> warehouse (GET_VENDOR_FORECASTING_REPORT).

Amazon's weekly customer-demand forecast per ASIN: mean and P70 / P80 / P90
units for each of the next 48 weeks. It is the forecast Amazon's buyers order
against, so it is the best leading indicator of the POs the vendor will receive.

!! SNAPSHOT-ONLY: AMAZON SERVES ONLY THE LATEST FORECAST. Past forecasts
!! cannot be requested (report-type docs, checked 2026-12-01), so every
!! generation not stored by a scheduled run is lost for good. Never delete
!! these rows (AGENTS.md data rule 3).

!! AMAZON CAN REPUBLISH A STALE FORECAST UNDER A NEW GENERATION DATE, with
!! every week moved forward (2026-12-06 = 2026-11-29 moved 7 days). The rows are
!! stored as served, and `stale_check` logs it `degraded` with a STALE: message.

Endpoint (Reports API 2021-06-30, vendor token): createReport with
reportOptions {sellingProgram} and NO date range -> poll -> download.

Table:
  amazon_vendor_forecast   one row per forecast generation x program x ASIN x forecast week

Verified live 2026-12-01 (US, RETAIL): one report per generation, one row
per ASIN x forecast week, 48 Sunday-to-Saturday weeks starting with the
generation's week.

USAGE:
  python amazon_vendor_forecast_sync.py                   # latest RETAIL forecast
  python amazon_vendor_forecast_sync.py --dry-run         # token check; no report, no writes
  python amazon_vendor_forecast_sync.py --selling-program FRESH
"""
from __future__ import annotations

import argparse
import sqlite3
import sys

from dotenv import load_dotenv

from warehouse import amazon_vendor as av
from warehouse import db as warehouse_db

load_dotenv()

PLATFORM = "amazon_vendor_forecast"
REPORT = "GET_VENDOR_FORECASTING_REPORT"

DDL = """
CREATE TABLE IF NOT EXISTS amazon_vendor_forecast (
    forecast_generation_date TEXT NOT NULL,  -- when Amazon produced this forecast
    selling_program          TEXT NOT NULL,  -- RETAIL | FRESH
    asin                     TEXT NOT NULL,
    week_start               TEXT NOT NULL,  -- forecast week, Sunday
    week_end                 TEXT,           -- Saturday
    mean_units               REAL,           -- Amazon's best estimate, no safety stock
    p70_units                REAL,           -- 70 % chance demand is at or below this
    p80_units                REAL,
    p90_units                REAL,
    last_updated_date        TEXT,           -- reportSpecification.lastUpdatedDate
    report_id                TEXT,
    synced_at                TEXT NOT NULL,
    PRIMARY KEY (forecast_generation_date, selling_program, asin, week_start)
);
"""


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(DDL)
    conn.commit()


def forecast_rows(doc: dict, program: str, report_id: str, stamp: str) -> list[dict]:
    spec = doc.get("reportSpecification") or {}
    rows = []
    for r in doc.get("forecastByAsin") or []:
        rows.append({
            "forecast_generation_date": r.get("forecastGenerationDate"),
            "selling_program": program,
            "asin": r.get("asin"),
            "week_start": r.get("startDate"),
            "week_end": r.get("endDate"),
            "mean_units": r.get("meanForecastUnits"),
            "p70_units": r.get("p70ForecastUnits"),
            "p80_units": r.get("p80ForecastUnits"),
            "p90_units": r.get("p90ForecastUnits"),
            "last_updated_date": spec.get("lastUpdatedDate"),
            "report_id": report_id,
            "synced_at": stamp,
        })
    bad = [r for r in rows if not (r["forecast_generation_date"] and r["asin"] and r["week_start"])]
    if bad:
        raise ValueError(f"{len(bad)} forecast row(s) missing generation date, ASIN or week")
    return rows


def store(conn: sqlite3.Connection, rows: list[dict]) -> tuple[int, list[str]]:
    """Upsert; returns (rows written, generation dates that were new)."""
    if not rows:
        return 0, []
    gens = sorted({r["forecast_generation_date"] for r in rows})
    have = {g for (g,) in conn.execute(
        f"SELECT DISTINCT forecast_generation_date FROM amazon_vendor_forecast "
        f"WHERE selling_program=? AND forecast_generation_date IN ({','.join('?' * len(gens))})",
        (rows[0]["selling_program"], *gens))}
    cols = list(rows[0].keys())
    with conn:
        conn.executemany(
            f"INSERT OR REPLACE INTO amazon_vendor_forecast ({', '.join(cols)}) "
            f"VALUES ({', '.join('?' for _ in cols)})",
            [tuple(r[c] for c in cols) for r in rows])
    return len(rows), [g for g in gens if g not in have]


def stale_check(conn: sqlite3.Connection, program: str, generation: str) -> dict | None:
    """Is `generation` the previous generation's numbers moved forward in time?

    Seen 2026-12-08: a new weekly generation was the previous one with every
    startDate moved 7 days later. Every row matched exactly (mean, P70, P80,
    P90) once each week was shifted back 7 days; comparing the same calendar
    week, only a few rows matched, mostly zeros. A forecast
    Amazon really refreshed always moves some numbers, so a stale one is one
    where every compared row matches and at least one of them is non-zero.

    Returns {previous, shift_days, rows} when stale, else None (also when there
    is no earlier generation or no week to compare)."""
    prev = conn.execute(
        "SELECT MAX(forecast_generation_date) FROM amazon_vendor_forecast "
        "WHERE selling_program=? AND forecast_generation_date < ?",
        (program, generation)).fetchone()[0]
    if not prev:
        return None
    shift = conn.execute("SELECT CAST(julianday(?) - julianday(?) AS INTEGER)",
                         (generation, prev)).fetchone()[0]
    compared, matched, nonzero = conn.execute(
        """SELECT COUNT(*),
                  COALESCE(SUM(n.mean_units IS o.mean_units AND n.p70_units IS o.p70_units
                               AND n.p80_units IS o.p80_units AND n.p90_units IS o.p90_units), 0),
                  COALESCE(SUM(COALESCE(n.mean_units, 0) != 0), 0)
           FROM amazon_vendor_forecast n
           JOIN amazon_vendor_forecast o
             ON o.selling_program = n.selling_program AND o.asin = n.asin
            AND o.forecast_generation_date = ?
            AND o.week_start = date(n.week_start, ?)
           WHERE n.selling_program = ? AND n.forecast_generation_date = ?""",
        (prev, f"-{shift} days", program, generation)).fetchone()
    if compared and matched == compared and nonzero:
        return {"previous": prev, "shift_days": shift, "rows": compared}
    return None


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--selling-program", default="RETAIL", choices=("RETAIL", "FRESH"))
    p.add_argument("--dry-run", action="store_true",
                   help="check the vendor token; request no report, write nothing")
    args = p.parse_args(argv)

    missing = av.missing_env()
    if missing:
        print(f"amazon_vendor_forecast_sync: missing env var(s) {', '.join(missing)}; "
              "skipping. See docs/amazon-vendor.md#setup.", file=sys.stderr)
        return 1
    print(f"Amazon vendor forecast: latest {args.selling_program} forecast", flush=True)
    if args.dry_run:
        av.access_token()
        print("dry run: vendor token exchange OK; no report requested, nothing written")
        return 0

    warehouse_db.init_db()
    conn = warehouse_db.connect()
    ensure_schema(conn)
    stamp = warehouse_db.now()
    try:
        report_id = av.create_report(REPORT, None, None, {"sellingProgram": args.selling_program})
        doc = av.wait_report(REPORT, report_id)
        rows = forecast_rows(doc, args.selling_program, report_id, stamp)
        written, new_gens = store(conn, rows)
        stale = {g: s for g in sorted({r["forecast_generation_date"] for r in rows})
                 if (s := stale_check(conn, args.selling_program, g))}
    except Exception as exc:  # noqa: BLE001
        conn.close()
        warehouse_db.log_sync(PLATFORM, stamp, 0, "error", str(exc)[:500])
        print(f"FAILED: {exc}", file=sys.stderr)
        return 1
    conn.close()
    if not rows:
        status, msg = "degraded", f"{args.selling_program}: report DONE with no forecast rows"
    else:
        gens = sorted({r["forecast_generation_date"] for r in rows})
        weeks = sorted({r["week_start"] for r in rows})
        status = "ok"
        msg = (f"{args.selling_program}: generation {', '.join(gens)} "
               f"({'new' if new_gens else 'already stored, refreshed'}), "
               f"{len({r['asin'] for r in rows})} ASINs x {len(weeks)} weeks "
               f"{weeks[0]}..{weeks[-1]}")
        if stale:
            # Upstream condition, not a failure: rows are stored as served, and
            # exit 0 keeps the pipeline green while warehouse_health ages the
            # `degraded` row (it escalates if Amazon keeps doing it).
            status = "degraded"
            msg += "; STALE: " + "; ".join(
                f"{g} is generation {s['previous']} moved {s['shift_days']} days later "
                f"({s['rows']} rows identical), not a new forecast"
                for g, s in stale.items())
    warehouse_db.log_sync(PLATFORM, stamp, written, status, msg)
    print(f"  [{status}] {msg}")
    return 0 if status == "ok" or (rows and stale) else 1


if __name__ == "__main__":
    raise SystemExit(main())
