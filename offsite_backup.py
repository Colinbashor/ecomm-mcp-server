"""Copy the warehouse's backups OFF this machine, to Google Cloud Storage.

WHY. backup_db.py keeps verified copies, but on the same disk as the database
it protects. A dead disk, a stolen laptop or ransomware takes the database and
every local backup together, and with them the history of every snapshot-only
table (inventory, rank, price: AGENTS.md data rule 3), which no API can ever
re-pull. A BigQuery mirror is not a restore source either: it is a copy for
querying, refreshed over trailing windows, and nothing here rebuilds SQLite
from it.

WHAT IT COPIES (each item independent; one failing never skips the next):
  warehouse   the newest weekly zip backup_db.py wrote and VERIFIED
              (WAREHOUSE_BACKUP_ZIPS >= 1; a final `warehouse-YYYY-MM-DD.db.zip`
              name only ever appears after its CRC check) ->
              gs://<bucket>/warehouse/<same name>
  <label>     each OFFSITE_BACKUP_EXTRA_DBS entry (`label=path`): another
              SQLite file you cannot rebuild. A consistent VACUUM INTO
              snapshot, zipped and CRC-verified with backup_db's helpers, made
              when the file changed since its last offsite copy or that copy
              is older than OFFSITE_BACKUP_REFRESH_DAYS ->
              gs://<bucket>/<label>/<label>-<source mtime>-copied-<date>.db.zip

SAFETY:
  * Uploads are resumable and refuse to overwrite (ifGenerationMatch=0). An
    object that already exists with the same size + CRC32C is "already
    offsite" (ok); one that exists but DIFFERS is an error, never replaced.
  * Every upload is verified twice: google-resumable-media checks the CRC32C
    of the bytes it sent, then the stored object's size + CRC32C are read
    back and compared with a CRC32C computed independently from the local file.
  * Nothing here deletes from the bucket. Give the bucket a retention policy
    (so not even this machine's own credential can delete or overwrite a copy
    for N days: ransomware, a bad script) and lifecycle rules to expire old
    copies. Setup, IAM and restore steps: docs/operations.md.

Skips (exit 0, no sync_log row) when OFFSITE_BACKUP_BUCKET is unset, like a
connector without credentials. Otherwise logs sync_log platform
`offsite_backup` (ok / error; rows_written stays 0), which warehouse_health
watches once it has run.

  python offsite_backup.py --dry-run    report what it would do, change nothing
  python offsite_backup.py              copy what is missing
  python offsite_backup.py --skip-extras    only the warehouse zip
"""
from __future__ import annotations

import argparse
import base64
import os
import re
import shutil
import sqlite3
import sys
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

from dotenv import load_dotenv

# Before backup_db / warehouse.db are imported, so a WAREHOUSE_DB or
# WAREHOUSE_BACKUP_DIR set only in .env reaches them too.
load_dotenv()

sys.path.insert(0, str(Path(__file__).resolve().parent))
import backup_db  # noqa: E402  (BACKUP_DIR + its zip write/verify helpers)
from warehouse import db as wdb  # noqa: E402

PLATFORM = "offsite_backup"
HERE = Path(__file__).resolve().parent
# NOT BACKUP_DIR itself: backup_db's sweep deletes *.partial there.
STAGE_DIR = backup_db.BACKUP_DIR / "offsite-staging"
LOCK_NAME = "offsite_backup.lock"
CHUNK = 64 * 1024 * 1024          # multiple of 256 KiB, as the resumable API requires
MAX_RECOVERIES = 20
API = "https://storage.googleapis.com/storage/v1"
UPLOAD_API = "https://storage.googleapis.com/upload/storage/v1"
SCOPES = ["https://www.googleapis.com/auth/devstorage.read_write"]
_LABEL = re.compile(r"^[a-z0-9][a-z0-9_-]*$")


def bucket() -> str:
    return os.environ.get("OFFSITE_BACKUP_BUCKET", "").strip()


def refresh_days() -> int:
    """Re-upload an UNCHANGED extra database after this long, so a bucket
    lifecycle rule can never expire its only copy. Keep it well under the
    lifecycle delete age for the extras' prefixes."""
    raw = os.environ.get("OFFSITE_BACKUP_REFRESH_DAYS", "").strip()
    return int(raw) if raw else 60


def extra_dbs(raw: str | None = None) -> list[tuple[str, Path]]:
    """OFFSITE_BACKUP_EXTRA_DBS as [(label, path)]: comma-separated
    `label=path` pairs. A relative path is taken from the repo directory.
    Malformed entries raise, so a typo is an error row, not a silent skip."""
    raw = os.environ.get("OFFSITE_BACKUP_EXTRA_DBS", "") if raw is None else raw
    out: list[tuple[str, Path]] = []
    for part in (p.strip() for p in raw.split(",")):
        if not part:
            continue
        label, sep, path = (s.strip() for s in part.partition("="))
        if not sep or not path or not _LABEL.match(label) or label == "warehouse":
            raise ValueError(
                f"OFFSITE_BACKUP_EXTRA_DBS entry {part!r}: expected label=path, "
                "label lowercase letters/digits/_/- and not 'warehouse'")
        if label in {lbl for lbl, _ in out}:
            raise ValueError(f"OFFSITE_BACKUP_EXTRA_DBS: label {label!r} given twice")
        p = Path(path)
        out.append((label, p if p.is_absolute() else HERE / p))
    return out


@dataclass
class ItemResult:
    name: str
    ok: bool
    note: str


# ---- local side ----------------------------------------------------------------

def newest_verified_zip(dest: Path | None = None) -> Path | None:
    """backup_db renames a zip to its final name only after _verify_zip, so
    every dated `.db.zip` here is a verified one (a `.partial` never matches)."""
    dest = backup_db.BACKUP_DIR if dest is None else dest
    zips = sorted(dest.glob("warehouse-[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9].db.zip"))
    return zips[-1] if zips else None


def local_crc32c(path: Path) -> str:
    """Base64 CRC32C, the form GCS reports in object metadata."""
    import google_crc32c
    c = google_crc32c.Checksum()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(8 * 1024 * 1024), b""):
            c.update(block)
    return base64.b64encode(c.digest()).decode("ascii")


def mtime_stamp(path: Path) -> str:
    return datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc).strftime("%Y-%m-%dT%H%MZ")


def stage_reserve_bytes() -> int:
    """Free space to leave for the next nightly backup when staging a
    snapshot: what backup_db itself will need tomorrow (zip day included).
    0 when there is no warehouse database to back up."""
    try:
        return backup_db.required_bytes(date.today() + timedelta(days=1))[1]
    except OSError:
        return 0


def snapshot_zip(src: Path, stage: Path, stamp: str) -> Path:
    """Consistent copy of a live SQLite db (VACUUM INTO, one read snapshot,
    safe beside writers in WAL mode), zipped and CRC-verified with
    backup_db's helpers. The unzipped copy is removed; the zip is returned."""
    stage.mkdir(parents=True, exist_ok=True)
    need = int(src.stat().st_size * 1.5) + stage_reserve_bytes()
    free = shutil.disk_usage(stage).free
    if free < need:
        raise RuntimeError(f"not enough disk to stage {src.name}: {free / 1e9:.1f} GB free, "
                           f"need {need / 1e9:.1f} GB (keeps room for the nightly backup)")
    copy = stage / f"{src.stem}-{stamp}.db"
    zpath = stage / f"{src.stem}-{stamp}.db.zip"
    for p in (copy, zpath):
        p.unlink(missing_ok=True)
    con = sqlite3.connect(f"file:{src.as_posix()}?mode=ro", uri=True,
                          timeout=wdb.BUSY_TIMEOUT_SECONDS)
    try:
        con.execute("VACUUM INTO ?", (str(copy),))
    finally:
        con.close()
    check = sqlite3.connect(f"file:{copy.as_posix()}?mode=ro", uri=True)
    try:
        if check.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()[0] <= 0:
            raise RuntimeError(f"snapshot of {src.name} has no schema")
    finally:
        check.close()
    backup_db._write_zip(copy, zpath)
    backup_db._verify_zip(zpath, copy)
    copy.unlink()
    return zpath


def clear_stage(stage: Path | None = None) -> None:
    """Leftovers from a run that died. Only this script writes here, and
    main() holds the stage lock first, so nothing found belongs to a live run."""
    stage = STAGE_DIR if stage is None else stage
    if stage.exists():
        for p in stage.iterdir():
            if p.is_file() and p.name != LOCK_NAME:
                p.unlink(missing_ok=True)


def acquire_stage_lock():
    """The open lock file, or None when another run holds it. Released by the
    OS if the holder dies, so a crash never wedges the next run."""
    STAGE_DIR.mkdir(parents=True, exist_ok=True)
    f = open(STAGE_DIR / LOCK_NAME, "a+b")
    try:
        backup_db._lock_file(f, True)
    except OSError as e:
        f.close()
        if e.errno in backup_db._LOCK_BUSY:
            return None
        raise
    return f


# ---- GCS side ------------------------------------------------------------------

def gcs_session():
    """OFFSITE_BACKUP_SA_KEY_PATH (a service-account key file) when set, else
    Application Default Credentials, with a warning: user ADC expires, and a
    scheduled copy that silently stops is the failure this script exists for."""
    from google.auth.transport.requests import AuthorizedSession
    key = os.environ.get("OFFSITE_BACKUP_SA_KEY_PATH", "").strip()
    if key:
        from google.oauth2 import service_account
        creds = service_account.Credentials.from_service_account_file(key, scopes=SCOPES)
    else:
        import google.auth
        print("WARNING: OFFSITE_BACKUP_SA_KEY_PATH not set; using Application "
              "Default Credentials, which can expire", file=sys.stderr)
        creds, _ = google.auth.default(scopes=SCOPES)
    return AuthorizedSession(creds)


def get_object(session, name: str) -> dict | None:
    r = session.get(f"{API}/b/{bucket()}/o/{quote(name, safe='')}",
                    params={"fields": "name,size,crc32c,timeCreated,metadata"}, timeout=60)
    if r.status_code == 404:
        return None
    r.raise_for_status()
    return r.json()


def list_objects(session, prefix: str) -> list[dict]:
    items, token = [], None
    while True:
        params = {"prefix": prefix,
                  "fields": "items(name,size,crc32c,timeCreated,metadata),nextPageToken"}
        if token:
            params["pageToken"] = token
        r = session.get(f"{API}/b/{bucket()}/o", params=params, timeout=60)
        r.raise_for_status()
        body = r.json()
        items.extend(body.get("items", []))
        token = body.get("nextPageToken")
        if not token:   # stop on the absence of a next page, never on a short one
            return items


def upload(session, path: Path, name: str, metadata: dict[str, str]) -> None:
    """Resumable upload that will not overwrite. The caller reads the stored
    object back to verify it (a recover() that finds every byte already sent
    finishes the upload without a final response to inspect)."""
    from google.resumable_media import common
    from google.resumable_media.requests import ResumableUpload
    url = f"{UPLOAD_API}/b/{bucket()}/o?uploadType=resumable&ifGenerationMatch=0"
    up = ResumableUpload(url, CHUNK, checksum="crc32c")
    recoveries = 0
    with open(path, "rb") as stream:
        up.initiate(session, stream, {"name": name, "metadata": metadata},
                    "application/zip", total_bytes=path.stat().st_size, timeout=(60, 300))
        while not up.finished:
            try:
                up.transmit_next_chunk(session, timeout=(60, 600))
            except common.DataCorruption:
                raise   # the bytes GCS stored do not match the bytes sent: never retry into that
            except Exception:
                recoveries += 1
                if recoveries > MAX_RECOVERIES or not up.invalid:
                    raise
                time.sleep(min(60, 5 * recoveries))
                up.recover(session)


def ensure_offsite(session, path: Path, name: str, metadata: dict[str, str],
                   dry_run: bool) -> ItemResult:
    """Upload `path` as `name` unless an identical copy is already there."""
    size = path.stat().st_size
    crc = local_crc32c(path)
    existing = get_object(session, name)
    if existing is not None:
        if int(existing["size"]) == size and existing.get("crc32c") == crc:
            return ItemResult(name, True, f"{name} already offsite ({size / 1e9:.1f} GB, crc32c matches)")
        return ItemResult(name, False, f"{name} exists offsite but DIFFERS from the local file "
                                       f"(size {existing['size']} vs {size}); not overwritten")
    if dry_run:
        return ItemResult(name, True, f"would upload {name} ({size / 1e9:.1f} GB)")
    t0 = time.monotonic()
    upload(session, path, name, metadata)
    stored = get_object(session, name)
    if stored is None or int(stored["size"]) != size or stored.get("crc32c") != crc:
        return ItemResult(name, False, f"{name} uploaded but read-back did not match the local file")
    mins = (time.monotonic() - t0) / 60
    return ItemResult(name, True, f"uploaded {name} ({size / 1e9:.1f} GB in {mins:.0f} min, crc32c verified)")


# ---- the items -----------------------------------------------------------------

def copy_warehouse_zip(session, dry_run: bool) -> ItemResult:
    z = newest_verified_zip()
    if z is None:
        return ItemResult("warehouse", False,
                          f"no verified weekly zip in {backup_db.BACKUP_DIR} "
                          "(set WAREHOUSE_BACKUP_ZIPS=1 or more so backup_db.py writes one)")
    return ensure_offsite(session, z, f"warehouse/{z.name}",
                          {"source_mtime": mtime_stamp(z)}, dry_run)


def needs_refresh(remote: list[dict], stamp: str, now: datetime,
                  max_age_days: int | None = None) -> bool:
    """True when no offsite copy has this source mtime, or the newest is old
    enough that a bucket lifecycle rule could soon expire it."""
    if not remote:
        return True
    newest = max(remote, key=lambda o: o["timeCreated"])
    if (newest.get("metadata") or {}).get("source_mtime") != stamp:
        return True
    created = datetime.fromisoformat(newest["timeCreated"].replace("Z", "+00:00"))
    limit = refresh_days() if max_age_days is None else max_age_days
    return now - created > timedelta(days=limit)


def copy_extra_db(session, label: str, src: Path, dry_run: bool) -> ItemResult:
    if not src.exists():
        return ItemResult(label, False, f"{src} not found")
    stamp = mtime_stamp(src)
    remote = list_objects(session, f"{label}/")
    if not needs_refresh(remote, stamp, datetime.now(timezone.utc)):
        return ItemResult(label, True, f"{label} unchanged since its offsite copy (source {stamp})")
    if dry_run:
        return ItemResult(label, True, f"would snapshot, zip and upload {src.name} (source {stamp}, "
                                       f"{src.stat().st_size / 1e9:.1f} GB unzipped)")
    zpath = snapshot_zip(src, STAGE_DIR, stamp)
    try:
        when = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        return ensure_offsite(session, zpath, f"{label}/{label}-{stamp}-copied-{when}.db.zip",
                              {"source_mtime": stamp}, dry_run=False)
    finally:
        zpath.unlink(missing_ok=True)


def summarize(results: list[ItemResult]) -> tuple[str, str]:
    status = "ok" if results and all(r.ok for r in results) else "error"
    return status, f"gs://{bucket()}: " + "; ".join(r.note for r in results)


def run(dry_run: bool, skip_extras: bool) -> list[ItemResult]:
    results: list[ItemResult] = []
    try:
        extras = [] if skip_extras else extra_dbs()
        session = gcs_session()
    except Exception as e:  # noqa: BLE001 - bad config or no credentials: still log a row
        return [ItemResult("setup", False, f"FAILED before copying: {type(e).__name__}: {e}")]
    items = [("warehouse", lambda: copy_warehouse_zip(session, dry_run))]
    items += [(label, (lambda lbl=label, s=src: copy_extra_db(session, lbl, s, dry_run)))
              for label, src in extras]
    for label, fn in items:
        try:
            results.append(fn())
        except Exception as e:  # noqa: BLE001 - one item failing must not skip the next
            results.append(ItemResult(label, False, f"{label} FAILED: {type(e).__name__}: {e}"))
    return results


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--dry-run", action="store_true", help="report only; upload and stage nothing")
    p.add_argument("--skip-extras", action="store_true",
                   help="only the warehouse zip, not OFFSITE_BACKUP_EXTRA_DBS")
    args = p.parse_args(argv)

    if not bucket():
        print("offsite_backup: skipped - OFFSITE_BACKUP_BUCKET is not set", flush=True)
        return 0

    started = wdb.now()
    lock = None
    if args.dry_run:
        results = run(dry_run=True, skip_extras=args.skip_extras)
    else:
        try:
            lock = acquire_stage_lock()
        except OSError as e:
            results = [ItemResult("setup", False, f"could not open the stage lock: {e}")]
        else:
            if lock is None:
                results = [ItemResult("setup", False, "refusing to start: another "
                                      f"offsite_backup run holds {STAGE_DIR / LOCK_NAME}")]
            else:
                try:
                    clear_stage()
                    results = run(dry_run=False, skip_extras=args.skip_extras)
                finally:
                    backup_db.release_lock(lock)
    status, msg = summarize(results)
    print(f"{status}: {msg}", flush=True)
    if not args.dry_run:
        try:
            wdb.log_sync(PLATFORM, started, 0, status, msg)
        except Exception as e:  # noqa: BLE001
            print(f"COULD NOT WRITE sync_log ({type(e).__name__}: {e})", file=sys.stderr)
            return 1
    return 0 if status == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())
