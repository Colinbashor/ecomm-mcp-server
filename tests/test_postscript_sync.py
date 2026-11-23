"""Hermetic tests for postscript_sync.py: no network, in-memory database."""
from __future__ import annotations

import sqlite3
import unittest
from unittest import mock

import postscript_sync as ps


def _sub(i: int, created="2026-01-02T03:04:05Z", promo=True, cust=None) -> dict:
    return {"id": f"s_{i}", "created_at": created, "updated_at": created,
            "email": "x@example.com", "phone_number": "+15550100",
            "shopify_customer_id": cust,
            "subscriptions": {"promotional": {"can_send": promo},
                              "transactional": {"can_send": True}},
            "tags": [{"name": "vip"}, "a"]}


def _conn():
    c = sqlite3.connect(":memory:")
    ps.ensure_schema(c)
    return c


class SchemaTests(unittest.TestCase):
    def test_idempotent(self) -> None:
        c = _conn()
        ps.ensure_schema(c)
        names = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertTrue({"postscript_subscribers", "postscript_subscriber_daily",
                         "postscript_keywords_daily"} <= names)


class EnvTests(unittest.TestCase):
    def test_missing_key_exits(self) -> None:
        with mock.patch.dict(ps.os.environ, {"POSTSCRIPT_SECRET_KEY": ""}):
            with self.assertRaises(SystemExit):
                ps.check_required_env()

    def test_bad_max_pages_falls_back(self) -> None:
        with mock.patch.dict(ps.os.environ, {"POSTSCRIPT_MAX_PAGES": "abc"}):
            self.assertEqual(ps.max_pages(), ps.DEFAULT_MAX_PAGES)


class RowTests(unittest.TestCase):
    def test_row_shape_and_no_pii(self) -> None:
        row = ps._row(_sub(1, cust=1000000000001), "t")
        self.assertEqual(row[0], "s_1")
        self.assertEqual(row[3], "1000000000001")
        self.assertEqual(row[4:8], (1, 1, 1, 1))
        self.assertEqual(row[8], "vip,a")
        self.assertNotIn("x@example.com", row)

    def test_legacy_id_fallback(self) -> None:
        s = _sub(1)
        del s["id"]
        s["ps_id"] = 42
        self.assertEqual(ps._row(s, "t")[0], "42")


class PullTests(unittest.TestCase):
    def _pull(self, pages, **kw):
        c = _conn()
        it = iter(pages)
        with mock.patch.object(ps, "_get", side_effect=lambda *a, **k: next(it)):
            n = ps.pull_subscribers(None, c, "created_at", "2026-01-01T00:00:00Z", **kw)
        return c, n

    def test_follows_cursor_and_stops_without_one(self) -> None:
        c, n = self._pull([
            {"subscribers": [_sub(1), _sub(2)], "next_cursor": "a", "page_info": {"total_pages": 2}},
            {"subscribers": [_sub(3)], "next_cursor": None},
        ])
        self.assertEqual(n, 3)
        self.assertEqual(c.execute("SELECT COUNT(*) FROM postscript_subscribers").fetchone()[0], 3)

    def test_short_page_does_not_stop(self) -> None:
        # A page of one row with a cursor is NOT the end; only no cursor / empty is.
        _, n = self._pull([
            {"subscribers": [_sub(1)], "next_cursor": "a", "page_info": {"total_pages": 2}},
            {"subscribers": [_sub(2)], "next_cursor": "b"},
            {"subscribers": [], "next_cursor": "c"},
        ])
        self.assertEqual(n, 2)

    def test_ignored_filter_guard(self) -> None:
        with mock.patch.dict(ps.os.environ, {"POSTSCRIPT_MAX_PAGES": "10"}):
            with self.assertRaises(RuntimeError):
                self._pull([{"subscribers": [_sub(1)], "next_cursor": None,
                             "page_info": {"total_pages": 11}}])
            _, n = self._pull([{"subscribers": [_sub(1)], "next_cursor": None,
                                "page_info": {"total_pages": 11}}], allow_large=True)
            self.assertEqual(n, 1)


class DailyTests(unittest.TestCase):
    def test_rebuild_daily(self) -> None:
        c = _conn()
        for i, (d, promo, cust) in enumerate([("2026-01-02", True, "9"),
                                              ("2026-01-02", False, None),
                                              ("2026-01-03", True, None)]):
            c.execute("""INSERT INTO postscript_subscribers
                (ps_id, created_at, shopify_customer_id, promo_can_send) VALUES (?,?,?,?)""",
                      (f"s_{i}", d + "T00:00:00Z", cust, int(promo)))
        self.assertEqual(ps.rebuild_daily(c, "2026-01-01"), 2)
        self.assertEqual(c.execute(
            "SELECT new_subscribers, new_promo_sendable, new_with_shopify_customer "
            "FROM postscript_subscriber_daily WHERE date='2026-01-02'").fetchone(), (2, 1, 1))


class StatusTests(unittest.TestCase):
    def test_empty_is_degraded(self) -> None:
        self.assertEqual(ps._status(0), "degraded")
        self.assertEqual(ps._status(3), "ok")

    def _run(self, kw_rows=None, kw_exc=None, sub_rows=0):
        logged = []
        conn = _conn()
        with mock.patch.object(ps.db, "init_db"), \
                mock.patch.object(ps.db, "connect", return_value=conn), \
                mock.patch.object(ps.db, "log_sync", side_effect=lambda *a: logged.append(a)), \
                mock.patch.object(ps, "_session", return_value=None), \
                mock.patch.object(ps, "sync_keywords", side_effect=kw_exc, return_value=kw_rows), \
                mock.patch.object(ps, "pull_subscribers", return_value=sub_rows):
            errors = ps.run(7, None, False)
        return errors, {a[0]: a[3] for a in logged}

    def test_empty_pulls_log_degraded(self) -> None:
        errors, st = self._run(kw_rows=0, sub_rows=0)
        self.assertEqual(errors, 0)
        self.assertEqual(st, {"postscript_keywords": "degraded",
                              "postscript_subscribers": "degraded"})

    def test_keyword_failure_does_not_block_subscribers(self) -> None:
        errors, st = self._run(kw_exc=RuntimeError("boom"), sub_rows=5)
        self.assertEqual(errors, 1)
        self.assertEqual(st["postscript_keywords"], "error")
        self.assertEqual(st["postscript_subscribers"], "ok")


if __name__ == "__main__":
    unittest.main()
