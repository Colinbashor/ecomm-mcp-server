"""offsite_backup.py: the off-machine copy of the weekly zip and extra databases.

Hermetic: no network, no warehouse.db. GCS is a fake session; the snapshot
path runs against a tiny SQLite file in a temp dir.
"""
from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

import offsite_backup as ob

ROOT = Path(__file__).resolve().parents[1]


class _Resp:
    def __init__(self, status, body=None):
        self.status_code, self._body = status, body or {}

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class FakeSession:
    """GET object -> 404 or a stored record; list -> stored records."""

    def __init__(self, objects=None):
        self.objects = dict(objects or {})

    def get(self, url, params=None, timeout=None):
        if url.endswith("/o"):
            prefix = params.get("prefix", "")
            return _Resp(200, {"items": [o for n, o in self.objects.items()
                                         if n.startswith(prefix)]})
        name = url.rsplit("/o/", 1)[1].replace("%2F", "/")
        return _Resp(200, self.objects[name]) if name in self.objects else _Resp(404)


BUCKET_ENV = {"OFFSITE_BACKUP_BUCKET": "example-warehouse-backups"}


class ConfigTests(unittest.TestCase):
    def test_extra_dbs_parse(self) -> None:
        absolute = Path(tempfile.gettempdir()) / "side.db"   # absolute on every OS
        got = ob.extra_dbs(f"side={absolute}, terms = rel/terms.db")
        self.assertEqual([lbl for lbl, _ in got], ["side", "terms"])
        self.assertEqual(got[0][1], absolute)
        self.assertEqual(got[1][1], ob.HERE / "rel" / "terms.db")
        self.assertEqual(ob.extra_dbs(""), [])

    def test_bad_extra_dbs_are_errors_not_silent_skips(self) -> None:
        for raw in ("nolabel", "=x.db", "Bad Label=x.db", "warehouse=x.db",
                    "a=x.db,a=y.db", "a="):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                ob.extra_dbs(raw)

    def test_refresh_days_default_and_override(self) -> None:
        with patch.dict(os.environ, {"OFFSITE_BACKUP_REFRESH_DAYS": ""}):
            self.assertEqual(ob.refresh_days(), 60)
        with patch.dict(os.environ, {"OFFSITE_BACKUP_REFRESH_DAYS": "30"}):
            self.assertEqual(ob.refresh_days(), 30)


class LocalTests(unittest.TestCase):
    def test_newest_zip_ignores_partials_and_undated_names(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            for n in ("warehouse-2026-11-08.db.zip", "warehouse-2026-11-15.db.zip",
                      "warehouse-2026-11-22.db.zip.partial",
                      "warehouse-before-upgrade.db.zip"):
                (d / n).write_bytes(b"x")
            self.assertEqual(ob.newest_verified_zip(d).name, "warehouse-2026-11-15.db.zip")
            self.assertIsNone(ob.newest_verified_zip(d / "missing"))

    def test_crc32c_is_gcs_base64_form(self) -> None:
        pytest.importorskip("google_crc32c")
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "f"
            p.write_bytes(b"hello world")
            self.assertEqual(ob.local_crc32c(p), "yZRlqg==")   # GCS's documented example value

    def test_snapshot_is_a_verified_zip_and_leaves_no_raw_copy(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            src = d / "side.db"
            con = sqlite3.connect(src)
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("CREATE TABLE t (x)")
            con.execute("INSERT INTO t (x) VALUES (1)")
            con.commit()
            stage = d / "stage"
            with patch.object(ob, "stage_reserve_bytes", return_value=0):
                z = ob.snapshot_zip(src, stage, "2026-11-06T0419Z")
            con.close()
            self.assertTrue(z.name.endswith(".db.zip"))
            with zipfile.ZipFile(z) as zf:
                self.assertIsNone(zf.testzip())
            self.assertEqual([p.name for p in stage.iterdir()], [z.name])

    def test_snapshot_refuses_when_disk_is_tight(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            src = Path(d) / "a.db"
            con = sqlite3.connect(src)
            con.execute("CREATE TABLE t (x)")
            con.close()
            with patch.object(ob, "stage_reserve_bytes", return_value=10**18):
                with self.assertRaisesRegex(RuntimeError, "not enough disk"):
                    ob.snapshot_zip(src, Path(d) / "stage", "s")

    def test_clear_stage_keeps_the_lock_file(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            (d / ob.LOCK_NAME).write_bytes(b"")
            (d / "side-x.db.zip").write_bytes(b"x")
            ob.clear_stage(d)
            self.assertEqual([p.name for p in d.iterdir()], [ob.LOCK_NAME])


class EnsureOffsiteTests(unittest.TestCase):
    def setUp(self) -> None:
        pytest.importorskip("google_crc32c")
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "warehouse-2026-11-15.db.zip"
        self.path.write_bytes(b"hello world")
        self.name = "warehouse/warehouse-2026-11-15.db.zip"
        self.good = {"name": self.name, "size": "11", "crc32c": "yZRlqg==",
                     "timeCreated": "2026-11-29T15:10:00.000Z"}
        env = patch.dict(os.environ, BUCKET_ENV)
        env.start()
        self.addCleanup(env.stop)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_identical_copy_is_already_offsite(self) -> None:
        s = FakeSession({self.name: self.good})
        with patch.object(ob, "upload") as up:
            r = ob.ensure_offsite(s, self.path, self.name, {}, dry_run=False)
        self.assertTrue(r.ok)
        self.assertIn("already offsite", r.note)
        up.assert_not_called()

    def test_a_different_copy_is_an_error_and_never_overwritten(self) -> None:
        s = FakeSession({self.name: dict(self.good, crc32c="AAAAAA==")})
        with patch.object(ob, "upload") as up:
            r = ob.ensure_offsite(s, self.path, self.name, {}, dry_run=False)
        self.assertFalse(r.ok)
        self.assertIn("not overwritten", r.note)
        up.assert_not_called()

    def test_dry_run_uploads_nothing(self) -> None:
        with patch.object(ob, "upload") as up:
            r = ob.ensure_offsite(FakeSession(), self.path, self.name, {}, dry_run=True)
        self.assertTrue(r.ok)
        self.assertIn("would upload", r.note)
        up.assert_not_called()

    def test_upload_is_verified_by_read_back(self) -> None:
        s = FakeSession()

        def fake_upload(session, path, name, metadata):
            session.objects[name] = self.good

        with patch.object(ob, "upload", side_effect=fake_upload):
            r = ob.ensure_offsite(s, self.path, self.name, {}, dry_run=False)
        self.assertTrue(r.ok, r.note)
        self.assertIn("crc32c verified", r.note)

    def test_a_read_back_mismatch_is_an_error(self) -> None:
        s = FakeSession()

        def corrupt_upload(session, path, name, metadata):
            session.objects[name] = dict(self.good, crc32c="AAAAAA==")

        with patch.object(ob, "upload", side_effect=corrupt_upload):
            r = ob.ensure_offsite(s, self.path, self.name, {}, dry_run=False)
        self.assertFalse(r.ok)


class RefreshTests(unittest.TestCase):
    NOW = datetime(2026, 11, 29, 16, 0, tzinfo=timezone.utc)

    def _obj(self, stamp, days_ago):
        created = (self.NOW - timedelta(days=days_ago)).isoformat().replace("+00:00", "Z")
        return {"timeCreated": created, "metadata": {"source_mtime": stamp}}

    def test_no_copy_needs_one(self) -> None:
        self.assertTrue(ob.needs_refresh([], "2026-11-06T0419Z", self.NOW, 60))

    def test_unchanged_recent_copy_is_enough(self) -> None:
        self.assertFalse(ob.needs_refresh([self._obj("2026-11-06T0419Z", 20)],
                                          "2026-11-06T0419Z", self.NOW, 60))

    def test_a_changed_source_needs_a_copy(self) -> None:
        self.assertTrue(ob.needs_refresh([self._obj("2026-10-06T0400Z", 5)],
                                         "2026-11-06T0419Z", self.NOW, 60))

    def test_an_old_copy_is_refreshed_before_lifecycle_can_expire_it(self) -> None:
        self.assertTrue(ob.needs_refresh([self._obj("2026-11-06T0419Z", 61)],
                                         "2026-11-06T0419Z", self.NOW, 60))


class MainTests(unittest.TestCase):
    def setUp(self) -> None:
        self.stage = tempfile.TemporaryDirectory()
        self.addCleanup(self.stage.cleanup)
        for target, value in ((ob, "STAGE_DIR"), ):
            p = patch.object(target, value, Path(self.stage.name))
            p.start()
            self.addCleanup(p.stop)

    def test_no_bucket_skips_without_a_row(self) -> None:
        with patch.dict(os.environ, {"OFFSITE_BACKUP_BUCKET": ""}), \
             patch.object(ob.wdb, "log_sync") as log, \
             patch.object(ob, "gcs_session") as sess:
            self.assertEqual(ob.main([]), 0)
        log.assert_not_called()
        sess.assert_not_called()

    def test_no_credentials_still_logs_an_error_row(self) -> None:
        with patch.dict(os.environ, {**BUCKET_ENV, "OFFSITE_BACKUP_EXTRA_DBS": ""}), \
             patch.object(ob, "gcs_session", side_effect=RuntimeError("Reauthentication is needed")), \
             patch.object(ob.wdb, "log_sync") as log:
            code = ob.main([])
        self.assertEqual(code, 1)
        platform, _, rows, status, msg = log.call_args.args
        self.assertEqual((platform, rows, status), ("offsite_backup", 0, "error"))
        self.assertIn("Reauthentication", msg)

    def test_a_malformed_extras_setting_is_an_error_row(self) -> None:
        with patch.dict(os.environ, {**BUCKET_ENV, "OFFSITE_BACKUP_EXTRA_DBS": "oops"}), \
             patch.object(ob, "gcs_session", return_value=object()), \
             patch.object(ob.wdb, "log_sync") as log:
            self.assertEqual(ob.main([]), 1)
        self.assertEqual(log.call_args.args[3], "error")
        self.assertIn("OFFSITE_BACKUP_EXTRA_DBS", log.call_args.args[4])

    def test_one_item_failing_does_not_skip_the_next(self) -> None:
        with patch.dict(os.environ, {**BUCKET_ENV, "OFFSITE_BACKUP_EXTRA_DBS": "side=side.db"}), \
             patch.object(ob, "gcs_session", return_value=object()), \
             patch.object(ob, "copy_warehouse_zip", side_effect=OSError("disk")), \
             patch.object(ob, "copy_extra_db",
                          return_value=ob.ItemResult("side", True, "fine")) as extra, \
             patch.object(ob.wdb, "log_sync") as log:
            code = ob.main([])
        self.assertEqual(code, 1)
        extra.assert_called_once()
        self.assertIn("warehouse FAILED", log.call_args.args[4])

    def test_all_ok_logs_ok(self) -> None:
        with patch.dict(os.environ, {**BUCKET_ENV, "OFFSITE_BACKUP_EXTRA_DBS": ""}), \
             patch.object(ob, "gcs_session", return_value=object()), \
             patch.object(ob, "copy_warehouse_zip",
                          return_value=ob.ItemResult("warehouse", True, "already offsite")), \
             patch.object(ob.wdb, "log_sync") as log:
            self.assertEqual(ob.main([]), 0)
        self.assertEqual(log.call_args.args[3], "ok")

    def test_a_second_run_is_refused_while_one_holds_the_lock(self) -> None:
        held = ob.acquire_stage_lock()
        self.assertIsNotNone(held)
        try:
            with patch.dict(os.environ, BUCKET_ENV), \
                 patch.object(ob, "gcs_session") as sess, \
                 patch.object(ob.wdb, "log_sync") as log:
                self.assertEqual(ob.main([]), 1)
            sess.assert_not_called()
            self.assertIn("refusing to start", log.call_args.args[4])
        finally:
            ob.backup_db.release_lock(held)

    def test_dry_run_writes_no_row(self) -> None:
        with patch.dict(os.environ, BUCKET_ENV), \
             patch.object(ob, "gcs_session", side_effect=RuntimeError("x")), \
             patch.object(ob.wdb, "log_sync") as log:
            ob.main(["--dry-run"])
        log.assert_not_called()


class WiringTests(unittest.TestCase):
    def test_health_watches_it_once_it_has_run(self) -> None:
        import warehouse_health as wh
        self.assertIn(ob.PLATFORM, wh.DEFAULT_STATUS_PLATFORMS)

    def test_staging_is_outside_the_backup_sweep(self) -> None:
        """backup_db.sweep_partials deletes *.partial in BACKUP_DIR itself, so
        staging lives in a subfolder the sweep never descends into."""
        self.assertEqual(ob.STAGE_DIR.name, "offsite-staging")
        with tempfile.TemporaryDirectory() as d:
            stage = Path(d) / ob.STAGE_DIR.name
            stage.mkdir()
            staged = stage / "warehouse-2026-11-01.db.partial"
            staged.write_bytes(b"x")
            with patch.object(ob.backup_db, "BACKUP_DIR", Path(d)):
                ob.backup_db.sweep_partials()
            self.assertTrue(staged.exists())

    def test_documented_in_env_example(self) -> None:
        text = (ROOT / ".env.example").read_text(encoding="utf-8")
        for key in ("OFFSITE_BACKUP_BUCKET", "OFFSITE_BACKUP_SA_KEY_PATH",
                    "OFFSITE_BACKUP_EXTRA_DBS", "OFFSITE_BACKUP_REFRESH_DAYS"):
            self.assertIn(key, text)


if __name__ == "__main__":
    unittest.main()
