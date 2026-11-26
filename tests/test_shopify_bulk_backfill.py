"""Tests for shopify_bulk_backfill.py (order history via Bulk Operations).

The load-bearing properties:
  * Same rows as the daily connector. An order read through the bulk JSONL
    must produce exactly the `orders` rows and side-table rows that
    warehouse/connectors/shopify.py's sync() produces for the same order, and
    the bulk query must select the same line-item fields.
  * Resume is driven by what was ASKED (the state table), at a fields version
    the run can actually deliver; a month recorded only up to an earlier day
    is not done.
  * Three outcomes: ok, degraded + exit 75 (upstream pause, or every month
    empty), error. A run with nothing to do logs nothing.
  * Without read_all_orders, refuse rather than record old months as empty.

Hermetic: no network, and every DB test runs against a throwaway SQLite file.
"""
from __future__ import annotations

import io
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

import requests

import shopify_bulk_backfill as sbb
from warehouse import db, net
from warehouse.connectors import shopify

# ---- fixtures ---------------------------------------------------------------


def _item(sku, amount, orig, qty=1, allocs=()):
    return {"sku": sku, "title": f"Product {sku}", "quantity": qty,
            "discountedTotalSet": {"shopMoney": {"amount": amount, "currencyCode": "USD"}},
            "originalTotalSet": {"shopMoney": {"amount": orig}},
            "discountAllocations": list(allocs)}


def _alloc(amount, typename, method, target, **name):
    return {"allocatedAmountSet": {"shopMoney": {"amount": amount}},
            "discountApplication": {"__typename": typename, "allocationMethod": method,
                                    "targetSelection": target, **name}}


def _orders() -> list[dict]:
    """Two synthetic orders: duplicate-SKU lines, a free line, a code and an
    automatic discount, tags with whitespace, a customer and a guest."""
    return [
        {"id": "gid://shopify/Order/1", "name": "#1001", "createdAt": "2025-03-02T10:00:00Z",
         "displayFinancialStatus": "PAID", "sourceName": "web", "tags": ["gift", " VIP "],
         "customer": {"id": "gid://shopify/Customer/501"},
         "lineItems": [
             _item("A", "18.00", "20.00", 2,
                   [_alloc("2.00", "DiscountCodeApplication", "EACH", "ENTITLED", code="SAVE10")]),
             _item("A", "9.00", "10.00", 1,
                   [_alloc("1.00", "DiscountCodeApplication", "EACH", "ENTITLED", code="SAVE10")]),
             _item("B", "0.00", "0.00")]},
        {"id": "gid://shopify/Order/2", "name": "#1002", "createdAt": "2025-03-03T23:59:00Z",
         "displayFinancialStatus": "REFUNDED", "sourceName": "pos", "tags": [],
         "customer": None,
         "lineItems": [
             _item("C", "30.00", "40.00", 1,
                   [_alloc("10.00", "AutomaticDiscountApplication", "ACROSS", "ALL",
                           title="Spring")])]},
    ]


def _jsonl(orders: list[dict]) -> list[str]:
    """The bulk export shape: an order line, then one line per line item
    pointing back at it with __parentId."""
    out = []
    for o in orders:
        out.append(json.dumps({k: v for k, v in o.items() if k != "lineItems"}))
        out.extend(json.dumps({**li, "__parentId": o["id"]}) for li in o["lineItems"])
    return out


def _gql_nodes(orders: list[dict]) -> list[dict]:
    """The daily connector's paginated shape for the same orders."""
    return [{**{k: v for k, v in o.items() if k not in ("id", "lineItems")},
             "lineItems": {"nodes": o["lineItems"]}} for o in orders]


def _block(doc: str, token: str) -> str:
    """The text inside the first balanced { ... } following `token`."""
    i = doc.index("{", doc.index(token))
    depth = 0
    for j in range(i, len(doc)):
        depth += {"{": 1, "}": -1}.get(doc[j], 0)
        if depth == 0:
            return doc[i + 1:j]
    raise AssertionError("unbalanced braces")


def _norm(s: str) -> str:
    return " ".join(s.split())


# ---- the query --------------------------------------------------------------


class QueryParityTests(unittest.TestCase):
    def test_line_item_fields_match_the_daily_connector_exactly(self) -> None:
        daily = _block(_block(shopify._build_query(False), "lineItems"), "nodes")
        bulk = _block(_block(sbb.bulk_query_doc("2025-03-01", "2025-03-31"), "lineItems"), "node")
        self.assertEqual(_norm(bulk), _norm(daily))

    def test_order_fields_are_the_daily_connectors_plus_id(self) -> None:
        def scalars(block: str) -> set[str]:
            return set(block.split("lineItems")[0].split())
        daily = scalars(_block(shopify._build_query(False), "nodes"))
        bulk = scalars(_block(sbb.bulk_query_doc("2025-03-01", "2025-03-31"), "node"))
        self.assertEqual(bulk - daily, {"id"})
        self.assertEqual(daily - bulk, set())

    def test_customer_is_requested_only_with_the_scope(self) -> None:
        self.assertNotIn("customer", sbb.bulk_query_doc("2025-03-01", "2025-03-31", False))
        self.assertIn(shopify._CUSTOMER_FIELD,
                      sbb.bulk_query_doc("2025-03-01", "2025-03-31", True))

    def test_no_pagination_arguments_and_balanced_braces(self) -> None:
        doc = sbb.bulk_query_doc("2025-03-01", "2025-03-31", True)
        self.assertNotIn("first:", doc)
        self.assertNotIn("after:", doc)
        self.assertNotIn("%s", doc)
        self.assertEqual(doc.count("{"), doc.count("}"))

    def test_date_bounds_match_the_connectors_created_pass(self) -> None:
        doc = sbb.bulk_query_doc("2025-03-01", "2025-03-31")
        self.assertIn(json.dumps("created_at:>='2025-03-01T00:00:00Z' AND "
                                 "created_at:<='2025-03-31T23:59:59Z'"), doc)


# ---- rows ---------------------------------------------------------------------


class RowParityTests(unittest.TestCase):
    """The same orders through the daily sync() and through the bulk parse."""

    def _daily(self, orders: list[dict]) -> dict[str, list]:
        got: dict[str, list] = {"discounts": [], "customers": [], "tags": []}

        def fake_post(variables, query=None):
            hit = _gql_nodes(orders) if not variables["q"].startswith("updated_at") else []
            return {"orders": {"pageInfo": {"hasNextPage": False, "endCursor": None},
                               "nodes": hit}}

        with patch.dict(os.environ, {"SHOPIFY_CAPTURE_CUSTOMER": "1"}), \
                patch.object(shopify, "_post", fake_post), \
                patch.object(db, "upsert_shopify_discounts", side_effect=got["discounts"].extend), \
                patch.object(db, "upsert_shopify_order_customers",
                             side_effect=got["customers"].extend), \
                patch.object(db, "replace_shopify_order_tags", side_effect=got["tags"].extend):
            got["rows"] = shopify.sync("2025-03-01", "2025-03-31")
        return got

    def test_bulk_rows_are_identical_to_the_daily_connectors(self) -> None:
        daily = self._daily(_orders())
        bulk = sbb.parse_jsonl(_jsonl(_orders()))
        self.assertEqual(bulk.rows, daily["rows"])
        self.assertEqual(bulk.discounts, daily["discounts"])
        self.assertEqual(bulk.customers, daily["customers"])
        self.assertEqual(bulk.tags, daily["tags"])
        self.assertEqual(bulk.orders, 2)

    def test_duplicate_skus_are_summed_and_a_free_line_keeps_its_zero(self) -> None:
        rows = {r["sku"]: r for r in sbb.parse_jsonl(_jsonl(_orders())).rows}
        self.assertEqual((rows["A"]["quantity"], rows["A"]["total"], rows["A"]["original_total"]),
                         (3, 27.0, 30.0))
        self.assertEqual(rows["B"]["original_total"], 0.0)
        self.assertEqual(rows["A"]["platform"], "shopify")

    def test_every_line_item_is_kept_past_the_daily_50_cap(self) -> None:
        order = _orders()[0]
        order["lineItems"] = [_item(f"S{i}", "1.00", "1.00") for i in range(60)]
        self.assertEqual(len(sbb.parse_jsonl(_jsonl([order])).rows), 60)


class ParseTests(unittest.TestCase):
    def test_guest_checkout_is_recorded_and_absent_customer_is_not(self) -> None:
        parsed = sbb.parse_jsonl(_jsonl(_orders()))
        self.assertEqual({c["order_id"]: c["customer_id"] for c in parsed.customers},
                         {"#1001": "501", "#1002": None})
        no_field = [{k: v for k, v in o.items() if k != "customer"} for o in _orders()]
        self.assertEqual(sbb.parse_jsonl(_jsonl(no_field)).customers, [])

    def test_a_customer_split_onto_its_own_line_is_still_attached(self) -> None:
        order = {k: v for k, v in _orders()[0].items() if k != "customer"}
        lines = _jsonl([order]) + [json.dumps({"id": "gid://shopify/Customer/777",
                                               "__parentId": order["id"]})]
        self.assertEqual(sbb.parse_jsonl(lines).customers,
                         [{"order_id": "#1001", "customer_id": "777",
                           "order_date": "2025-03-02"}])

    def test_untagged_is_a_measured_zero_and_absent_tags_record_nothing(self) -> None:
        tags = {t["order_id"]: t["tags"] for t in sbb.parse_jsonl(_jsonl(_orders())).tags}
        self.assertEqual(tags, {"#1001": ["gift", "VIP"], "#1002": []})
        no_tags = [{k: v for k, v in o.items() if k != "tags"} for o in _orders()]
        self.assertEqual(sbb.parse_jsonl(_jsonl(no_tags)).tags, [])

    def test_a_child_without_its_order_is_a_damaged_export(self) -> None:
        orphan = json.dumps({**_item("Z", "1.00", "1.00"), "__parentId": "gid://shopify/Order/9"})
        with self.assertRaises(RuntimeError):
            sbb.parse_jsonl(_jsonl(_orders()) + [orphan])

    def test_blank_lines_and_bytes_are_accepted(self) -> None:
        lines = [b""] + [ln.encode() for ln in _jsonl(_orders())] + [""]
        parsed = sbb.parse_jsonl(lines)
        self.assertEqual((parsed.orders, parsed.lines_read), (2, 6))

    def test_an_empty_export_is_empty(self) -> None:
        parsed = sbb.parse_jsonl([])
        self.assertEqual((parsed.orders, parsed.rows, parsed.tags), (0, [], []))


# ---- windows and state -------------------------------------------------------


class WindowTests(unittest.TestCase):
    def test_months_are_clipped_to_the_range_and_newest_first(self) -> None:
        self.assertEqual(sbb.month_windows(date(2024, 11, 15), date(2025, 1, 3)), [
            (date(2025, 1, 1), date(2025, 1, 3)),
            (date(2024, 12, 1), date(2024, 12, 31)),
            (date(2024, 11, 15), date(2024, 11, 30))])

    def test_oldest_first_and_a_single_day(self) -> None:
        self.assertEqual(sbb.month_windows(date(2024, 2, 10), date(2024, 3, 31), True),
                         [(date(2024, 2, 10), date(2024, 2, 29)),
                          (date(2024, 3, 1), date(2024, 3, 31))])
        self.assertEqual(sbb.month_windows(date(2025, 5, 5), date(2025, 5, 5)),
                         [(date(2025, 5, 5), date(2025, 5, 5))])


class _TempDbCase(unittest.TestCase):
    def setUp(self) -> None:
        self._dir = tempfile.TemporaryDirectory()
        self.path = Path(self._dir.name) / "t.db"
        self._patch = patch.object(db, "DB_PATH", self.path)
        self._patch.start()

    def tearDown(self) -> None:
        self._patch.stop()
        self._dir.cleanup()

    def q(self, sql: str, args=()) -> list[tuple]:
        conn = sqlite3.connect(self.path)
        try:
            return [tuple(r) for r in conn.execute(sql, args)]
        finally:
            conn.close()


class StateTests(_TempDbCase):
    def setUp(self) -> None:
        super().setUp()
        db.init_db()
        self.conn = db.connect()
        sbb.ensure_state(self.conn)

    def tearDown(self) -> None:
        self.conn.close()
        super().tearDown()

    def _record(self, s, e, version, orders=1) -> None:
        parsed = sbb.Parsed(rows=[{}] * orders, orders=orders)
        sbb.record_window(self.conn, (s, e), parsed, 10, version)

    def test_a_recorded_month_is_done_at_its_version_and_below(self) -> None:
        self._record(date(2025, 3, 1), date(2025, 3, 31), 2)
        rec = sbb.state_rows(self.conn)
        march = (date(2025, 3, 1), date(2025, 3, 31))
        self.assertTrue(sbb.is_done(march, rec, 1))
        self.assertTrue(sbb.is_done(march, rec, 2))
        self.assertFalse(sbb.is_done(march, rec, 3))

    def test_a_month_recorded_to_an_earlier_day_is_not_done(self) -> None:
        self._record(date(2025, 3, 1), date(2025, 3, 20), 1)
        rec = sbb.state_rows(self.conn)
        self.assertFalse(sbb.is_done((date(2025, 3, 1), date(2025, 3, 31)), rec, 1))
        self.assertTrue(sbb.is_done((date(2025, 3, 5), date(2025, 3, 20)), rec, 1))

    def test_an_empty_month_is_recorded_as_asked(self) -> None:
        sbb.record_window(self.conn, (date(2025, 3, 1), date(2025, 3, 31)), sbb.Parsed(), 0, 1)
        self.assertEqual(self.q(f"SELECT orders, line_rows FROM {sbb.STATE_TABLE}"), [(0, 0)])
        self.assertTrue(sbb.is_done((date(2025, 3, 1), date(2025, 3, 31)),
                                    sbb.state_rows(self.conn), 1))

    def test_state_rows_without_a_table_or_connection(self) -> None:
        self.assertEqual(sbb.state_rows(None), [])
        self.assertEqual(sbb.state_rows(sqlite3.connect(":memory:")), [])


class NamedColumnTests(_TempDbCase):
    def test_record_survives_a_table_whose_columns_are_in_another_order(self) -> None:
        conn = sqlite3.connect(self.path)
        conn.execute(f"CREATE TABLE {sbb.STATE_TABLE} (done_at TEXT NOT NULL, "
                     "fields_version INTEGER NOT NULL, object_count INTEGER, "
                     "line_rows INTEGER NOT NULL, orders INTEGER NOT NULL, "
                     "win_end TEXT NOT NULL, win_start TEXT PRIMARY KEY)")
        conn.commit()
        sbb.ensure_state(conn)
        sbb.record_window(conn, (date(2025, 3, 1), date(2025, 3, 31)),
                          sbb.Parsed(rows=[{}, {}, {}], orders=2), 9, 1)
        conn.close()
        self.assertEqual(
            self.q(f"SELECT win_start, win_end, orders, line_rows, object_count, fields_version "
                   f"FROM {sbb.STATE_TABLE}"),
            [("2025-03-01", "2025-03-31", 2, 3, 9, 1)])


# ---- scope pre-flight ----------------------------------------------------------


class ScopeTests(unittest.TestCase):
    TODAY = date(2026, 6, 30)

    def test_unknown_or_granted_scopes_never_block(self) -> None:
        self.assertIsNone(sbb.scope_problem(None, None, self.TODAY))
        self.assertIsNone(sbb.scope_problem({"read_orders", "read_all_orders"},
                                            date(2020, 1, 1), self.TODAY))

    def test_missing_read_all_orders_blocks_history_and_auto_start(self) -> None:
        old = self.TODAY - timedelta(days=90)
        self.assertIn("read_all_orders", sbb.scope_problem({"read_orders"}, old, self.TODAY))
        # Auto-detect would itself only see 60 days back.
        self.assertIsNotNone(sbb.scope_problem({"read_orders"}, None, self.TODAY))

    def test_missing_read_all_orders_is_fine_inside_60_days(self) -> None:
        recent = self.TODAY - timedelta(days=30)
        self.assertIsNone(sbb.scope_problem({"read_orders"}, recent, self.TODAY))

    def test_granted_scopes_reads_access_scopes_and_fails_soft(self) -> None:
        ok = _Resp(200, {"access_scopes": [{"handle": "read_orders"},
                                           {"handle": "read_all_orders"}]})
        with patch.dict(os.environ, {"SHOPIFY_SHOP": "test.myshopify.com"}), \
                patch.object(shopify, "_access_token", return_value="tok"), \
                patch.object(net, "request", return_value=ok):
            self.assertEqual(sbb.granted_scopes(), {"read_orders", "read_all_orders"})
        with patch.dict(os.environ, {"SHOPIFY_SHOP": "test.myshopify.com"}), \
                patch.object(shopify, "_access_token", side_effect=RuntimeError("bad creds")):
            self.assertIsNone(sbb.granted_scopes())


# ---- transport ------------------------------------------------------------------


class _Resp:
    def __init__(self, status=200, payload=None, lines=(), text="", fail_mid_stream=False):
        self.status_code = status
        self._payload = payload if payload is not None else {}
        self._lines = list(lines)
        self.text = text
        self.headers: dict = {}
        self.closed = False
        self._fail = fail_mid_stream

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}")

    def iter_lines(self, decode_unicode=True):
        for i, ln in enumerate(self._lines):
            if self._fail and i == 1:
                raise requests.ConnectionError(
                    ("Connection broken", ConnectionResetError(10054, "reset")))
            yield ln

    def close(self):
        self.closed = True


class _ShopEnv(unittest.TestCase):
    def setUp(self) -> None:
        for p in (patch.dict(os.environ, {"SHOPIFY_SHOP": "test.myshopify.com"}),
                  patch.object(shopify, "_access_token", return_value="tok"),
                  patch.object(sbb.time, "sleep", lambda *_: None),
                  patch.object(net, "backoff", return_value=0)):
            p.start()
            self.addCleanup(p.stop)


class GqlTests(_ShopEnv):
    def test_throttled_is_waited_out(self) -> None:
        throttled = _Resp(200, {"errors": [{"extensions": {"code": "THROTTLED"}}]})
        with patch.object(net, "request", side_effect=[throttled, _Resp(200, {"data": {"x": 1}})]):
            self.assertEqual(sbb._gql("{ x }"), {"x": 1})

    def test_a_connection_reset_is_retried_through_net(self) -> None:
        reset = requests.ConnectionError(("aborted", ConnectionResetError(10054, "reset")))
        with patch.object(net.requests, "request",
                          side_effect=[reset, _Resp(200, {"data": {"x": 1}})]) as req:
            self.assertEqual(sbb._gql("{ x }"), {"x": 1})
        self.assertEqual(req.call_count, 2)

    def test_a_transient_status_outlasting_retries_is_a_pause(self) -> None:
        with patch.object(net, "request", return_value=_Resp(503, text="unavailable")):
            with self.assertRaises(sbb.UpstreamPause):
                sbb._gql("{ x }")

    def test_auth_failure_and_graphql_errors_are_errors_not_pauses(self) -> None:
        for resp in (_Resp(401, text="unauthorized"),
                     _Resp(200, {"errors": [{"message": "Field 'nope' doesn't exist"}]})):
            with patch.object(net, "request", return_value=resp):
                with self.assertRaises(RuntimeError) as cm:
                    sbb._gql("{ x }")
                self.assertNotIsInstance(cm.exception, sbb.UpstreamPause)


class _FakeShopify:
    """Answers _gql by query type, from per-type queues."""

    def __init__(self, submits=(), current=(), nodes=()):
        self.submits, self.current, self.nodes = list(submits), list(current), list(nodes)
        self.docs: list[str] = []

    def __call__(self, query: str) -> dict:
        self.docs.append(query)
        if "bulkOperationRunQuery" in query:
            return {"bulkOperationRunQuery": self.submits.pop(0)}
        if "currentBulkOperation" in query:
            return {"currentBulkOperation": self.current.pop(0)}
        if "node(id:" in query:
            return {"node": self.nodes.pop(0)}
        raise AssertionError(query)


def _accepted(op_id="gid://shopify/BulkOperation/1"):
    return {"bulkOperation": {"id": op_id, "status": "CREATED"}, "userErrors": []}


def _op(status, op_id="gid://shopify/BulkOperation/1", code=None, url=None, count="0"):
    return {"id": op_id, "status": status, "errorCode": code, "objectCount": count, "url": url}


BUSY = {"bulkOperation": None,
        "userErrors": [{"field": None, "message": "A bulk query operation for this app "
                                                  "and shop is already in progress"}]}


class BulkFlowTests(_ShopEnv):
    def _run(self, fake: _FakeShopify):
        with patch.object(sbb, "_gql", fake):
            return sbb.submit_bulk("{ orders { edges { node { id } } } }")

    def test_success_returns_url_and_count(self) -> None:
        fake = _FakeShopify([_accepted()], [_op("RUNNING"), _op("COMPLETED", url="u", count="42")])
        self.assertEqual(self._run(fake), ("u", 42))

    def test_an_empty_result_has_no_url(self) -> None:
        self.assertEqual(self._run(_FakeShopify([_accepted()], [_op("COMPLETED")])), (None, 0))

    def test_our_op_is_found_by_id_when_another_job_displaced_it(self) -> None:
        other = _op("RUNNING", op_id="gid://shopify/BulkOperation/99")
        fake = _FakeShopify([_accepted()], [other], [_op("COMPLETED", url="u", count="5")])
        self.assertEqual(self._run(fake), ("u", 5))

    def test_a_running_op_is_waited_out_then_ours_is_resubmitted(self) -> None:
        other = "gid://shopify/BulkOperation/99"
        fake = _FakeShopify([BUSY, _accepted()],
                            [_op("RUNNING", op_id=other), _op("FAILED", op_id=other,
                                                              code="INTERNAL_SERVER_ERROR"),
                             _op("COMPLETED", url="u", count="3")])
        # The other op's failure is not ours; ours still runs.
        self.assertEqual(self._run(fake), ("u", 3))
        self.assertEqual(sum("bulkOperationRunQuery" in d for d in fake.docs), 2)

    def test_shopify_failing_our_op_is_a_pause(self) -> None:
        for code in ("INTERNAL_SERVER_ERROR", "TIMEOUT"):
            with self.assertRaises(sbb.UpstreamPause):
                self._run(_FakeShopify([_accepted()], [_op("FAILED", code=code)]))

    def test_access_denied_or_a_cancel_is_an_error(self) -> None:
        for status, code in (("FAILED", "ACCESS_DENIED"), ("CANCELED", None)):
            with self.assertRaises(sbb.BulkOpFailed) as cm:
                self._run(_FakeShopify([_accepted()], [_op(status, code=code)]))
            self.assertNotIsInstance(cm.exception, sbb.UpstreamPause)

    def test_an_op_that_outruns_the_poll_budget_is_a_pause(self) -> None:
        with patch.object(sbb, "POLL_MAX_MIN", 1), patch.object(sbb, "POLL_SECONDS", 30):
            with self.assertRaises(sbb.UpstreamPause):
                self._run(_FakeShopify([_accepted()], [_op("RUNNING"), _op("RUNNING")]))

    def test_other_user_errors_are_errors(self) -> None:
        bad = {"bulkOperation": None, "userErrors": [{"field": ["query"], "message": "Invalid"}]}
        with self.assertRaises(RuntimeError) as cm:
            self._run(_FakeShopify([bad]))
        self.assertNotIsInstance(cm.exception, sbb.UpstreamPause)


class DownloadTests(_ShopEnv):
    def test_download_parses_and_closes(self) -> None:
        resp = _Resp(200, lines=_jsonl(_orders()))
        with patch.object(net, "request", return_value=resp):
            self.assertEqual(sbb.download_and_parse("https://signed.example/x.jsonl").orders, 2)
        self.assertTrue(resp.closed)

    def test_a_stream_dropped_mid_file_is_fetched_again(self) -> None:
        lines = _jsonl(_orders())
        with patch.object(net, "request", side_effect=[
                _Resp(200, lines=lines, fail_mid_stream=True), _Resp(200, lines=lines)]) as req:
            self.assertEqual(sbb.download_and_parse("https://signed.example/x.jsonl").orders, 2)
        self.assertEqual(req.call_count, 2)

    def test_a_transient_status_on_download_is_a_pause(self) -> None:
        with patch.object(net, "request", return_value=_Resp(503)):
            with self.assertRaises(sbb.UpstreamPause):
                sbb.download_and_parse("https://signed.example/x.jsonl")


# ---- main, end to end -----------------------------------------------------------


class MainTests(_TempDbCase):
    """Drives main() against a temp DB with submit/download faked per window."""

    ENV = {"SHOPIFY_SHOP": "test.myshopify.com", "SHOPIFY_CLIENT_ID": "id",
           "SHOPIFY_CLIENT_SECRET": "secret"}

    def setUp(self) -> None:
        super().setUp()
        self.submitted: list[str] = []
        self.export: dict[str, list[dict]] = {"2025-03": _orders(), "2025-04": []}
        self.fail_on: dict[str, Exception] = {}
        self.customer = False
        self.scopes: set[str] | None = {"read_orders", "read_all_orders"}
        for p in (patch.dict(os.environ, self.ENV),
                  patch.object(sbb, "load_dotenv", lambda *a, **k: None),
                  patch.object(sbb, "granted_scopes", lambda: self.scopes),
                  patch.object(sbb.shopify, "customer_capture_enabled", lambda: self.customer),
                  patch.object(sbb, "submit_bulk", self._submit),
                  patch.object(sbb, "download_and_parse", self._download),
                  patch.object(sbb, "oldest_order_date", lambda: date(2025, 3, 1))):
            p.start()
            self.addCleanup(p.stop)

    def _submit(self, doc: str):
        month = doc.split("created_at:>='")[1][:7]
        self.submitted.append(month)
        self.asked_customer = shopify._CUSTOMER_FIELD in doc
        if month in self.fail_on:
            raise self.fail_on[month]
        orders = self.export.get(month, [])
        return (f"https://signed.example/{month}.jsonl" if orders else None,
                sum(1 + len(o["lineItems"]) for o in orders))

    def _download(self, url: str):
        orders = self.export[url.rsplit("/", 1)[1][:7]]
        if not self.asked_customer:   # like Shopify: an unselected field is absent
            orders = [{k: v for k, v in o.items() if k != "customer"} for o in orders]
        return sbb.parse_jsonl(_jsonl(orders))

    def main(self, *argv) -> int:
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            return sbb.main(list(argv))

    def log(self) -> list[tuple]:
        return self.q("SELECT platform, status, rows_written FROM sync_log ORDER BY id")

    def test_a_full_run_writes_the_connectors_tables_and_logs_ok(self) -> None:
        self.assertEqual(self.main("--start", "2025-03-01", "--end", "2025-04-30"), 0)
        self.assertEqual(self.q("SELECT order_id, sku, quantity, total FROM orders "
                                "WHERE platform='shopify' ORDER BY order_id, sku"),
                         [("#1001", "A", 3, 27.0), ("#1001", "B", 1, 0.0),
                          ("#1002", "C", 1, 30.0)])
        self.assertEqual(self.q("SELECT COUNT(*) FROM shopify_order_discounts"), [(2,)])
        self.assertEqual(self.q("SELECT COUNT(*) FROM shopify_order_tag_coverage"), [(2,)])
        self.assertEqual(self.q("SELECT COUNT(*) FROM shopify_order_customers"), [(0,)])
        self.assertEqual(self.q(f"SELECT win_start, win_end, orders, fields_version "
                                f"FROM {sbb.STATE_TABLE} ORDER BY win_start"),
                         [("2025-03-01", "2025-03-31", 2, 1), ("2025-04-01", "2025-04-30", 0, 1)])
        self.assertEqual(self.log(), [("shopify_bulk_backfill", "ok", 3)])
        self.assertEqual(self.submitted, ["2025-04", "2025-03"])   # newest first

    def test_a_rerun_with_nothing_left_asks_nothing_and_logs_nothing(self) -> None:
        self.main("--start", "2025-03-01", "--end", "2025-04-30")
        self.submitted.clear()
        self.assertEqual(self.main("--start", "2025-03-01", "--end", "2025-04-30"), 0)
        self.assertEqual(self.submitted, [])
        self.assertEqual(len(self.log()), 1)

    def test_an_upstream_pause_keeps_finished_months_and_exits_75(self) -> None:
        self.fail_on["2025-03"] = sbb.UpstreamPause("bulk op FAILED: INTERNAL_SERVER_ERROR")
        self.assertEqual(self.main("--start", "2025-03-01", "--end", "2025-04-30"), 75)
        self.assertEqual(self.q(f"SELECT win_start FROM {sbb.STATE_TABLE}"), [("2025-04-01",)])
        self.assertEqual(self.log()[-1][:2], ("shopify_bulk_backfill", "degraded"))
        # The next run resumes with only the month that paused.
        del self.fail_on["2025-03"]
        self.submitted.clear()
        self.assertEqual(self.main("--start", "2025-03-01", "--end", "2025-04-30"), 0)
        self.assertEqual(self.submitted, ["2025-03"])

    def test_a_transport_failure_outlasting_retries_is_also_a_pause(self) -> None:
        self.fail_on["2025-04"] = requests.ConnectionError(
            ("aborted", ConnectionResetError(10054, "reset")))
        self.assertEqual(self.main("--start", "2025-03-01", "--end", "2025-04-30"), 75)

    def test_our_own_failure_logs_error_and_raises(self) -> None:
        self.fail_on["2025-04"] = sbb.BulkOpFailed("op", "FAILED", "ACCESS_DENIED")
        with self.assertRaises(sbb.BulkOpFailed):
            self.main("--start", "2025-03-01", "--end", "2025-04-30")
        self.assertEqual(self.log(), [("shopify_bulk_backfill", "error", 0)])
        self.assertEqual(self.q(f"SELECT COUNT(*) FROM {sbb.STATE_TABLE}"), [(0,)])

    def test_every_month_empty_is_degraded_not_ok(self) -> None:
        self.export = {}
        self.assertEqual(self.main("--start", "2025-03-01", "--end", "2025-04-30"), 75)
        self.assertEqual(self.log(), [("shopify_bulk_backfill", "degraded", 0)])

    def test_dry_run_writes_nothing_at_all(self) -> None:
        self.assertEqual(self.main("--start", "2025-03-01", "--end", "2025-04-30",
                                   "--dry-run"), 0)
        self.assertEqual(self.submitted, ["2025-04", "2025-03"])
        self.assertFalse(self.path.exists())

    def test_dry_run_respects_existing_state(self) -> None:
        self.main("--start", "2025-03-01", "--end", "2025-03-31")
        self.submitted.clear()
        self.main("--start", "2025-03-01", "--end", "2025-04-30", "--dry-run")
        self.assertEqual(self.submitted, ["2025-04"])
        self.assertEqual(len(self.log()), 1)

    def test_missing_read_all_orders_refuses_before_asking_anything(self) -> None:
        self.scopes = {"read_orders"}
        self.assertEqual(self.main("--start", "2025-03-01", "--end", "2025-04-30"), 1)
        self.assertEqual(self.submitted, [])
        self.assertEqual(self.main("--start", "2025-03-01", "--end", "2025-04-30",
                                   "--skip-scope-check"), 0)

    def test_start_defaults_to_the_stores_first_order(self) -> None:
        self.assertEqual(self.main("--end", "2025-04-30"), 0)
        self.assertEqual(sorted(self.submitted), ["2025-03", "2025-04"])

    def test_months_caps_the_run(self) -> None:
        self.main("--start", "2025-03-01", "--end", "2025-04-30", "--oldest-first", "--months", "1")
        self.assertEqual(self.submitted, ["2025-03"])

    def test_granting_read_customers_recrawls_months_crawled_without_it(self) -> None:
        self.main("--start", "2025-03-01", "--end", "2025-04-30")
        self.customer, self.submitted = True, []
        self.assertEqual(self.main("--start", "2025-03-01", "--end", "2025-04-30"), 0)
        self.assertEqual(sorted(self.submitted), ["2025-03", "2025-04"])
        self.assertEqual(self.q(f"SELECT DISTINCT fields_version FROM {sbb.STATE_TABLE}"),
                         [(sbb.CUSTOMER_FIELDS_VERSION,)])
        self.assertEqual(self.q("SELECT order_id, customer_id FROM shopify_order_customers "
                                "ORDER BY order_id"), [("#1001", "501"), ("#1002", None)])

    def test_redo_ignores_state(self) -> None:
        self.main("--start", "2025-03-01", "--end", "2025-04-30")
        self.submitted.clear()
        self.main("--start", "2025-03-01", "--end", "2025-04-30", "--redo")
        self.assertEqual(self.submitted, ["2025-04", "2025-03"])

    def test_status_makes_no_api_calls(self) -> None:
        self.main("--start", "2025-03-01", "--end", "2025-04-30")
        with patch.object(sbb, "_gql", side_effect=AssertionError("network")), \
                patch.object(sbb, "granted_scopes", side_effect=AssertionError("network")):
            self.assertEqual(self.main("--status", "--end", "2025-04-30"), 0)

    def test_missing_credentials_fail_clearly(self) -> None:
        with patch.dict(os.environ, {"SHOPIFY_CLIENT_SECRET": "", "SHOPIFY_ADMIN_TOKEN": ""}):
            self.assertEqual(self.main("--start", "2025-03-01"), 1)
        self.assertEqual(self.submitted, [])


if __name__ == "__main__":
    unittest.main()
