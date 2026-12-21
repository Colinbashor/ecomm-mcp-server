"""Hermetic tests for amazon_vendor_po_sync.py: no network, in-memory SQLite.

Pins: PO header/line shaping (ship windows, Cases -> eaches, net cost
roll-up, mixed-currency guard); status shaping (original vs current vs
cancelled quantity, accepted falling back to the detail rows); nextToken
paging and its runaway guard; the three passes (created, changed, open-PO
refresh) with dedupe; item replacement on an amended PO; first_seen_at
surviving re-pulls; coverage rows; `degraded` on an empty answer.
"""
from __future__ import annotations

import sqlite3
import unittest
from datetime import datetime, timezone
from unittest import mock

import amazon_vendor_po_sync as po
from warehouse import amazon_vendor as av

ENV = {"SPAPI_CLIENT_ID": "cid", "SPAPI_CLIENT_SECRET": "cs",
       "SPAPI_VENDOR_REFRESH_TOKEN": "vendor-rt", "SPAPI_MARKETPLACE_ID": "ATVPDKIKX0DER"}


def _m(x):
    return {"currencyCode": "USD", "amount": str(x)}


def order(num, state="Acknowledged", items=None, date="2026-11-25T06:23:55Z"):
    items = items if items is not None else [
        {"itemSequenceNumber": "1", "amazonProductIdentifier": "B01",
         "vendorProductIdentifier": "B01",
         "orderedQuantity": {"amount": 12, "unitOfMeasure": "Eaches", "unitSize": 1},
         "isBackOrderAllowed": False, "netCost": _m("25.16"), "listPrice": _m("38.4")},
        {"itemSequenceNumber": "2", "amazonProductIdentifier": "B02",
         "vendorProductIdentifier": "B02",
         "orderedQuantity": {"amount": 2, "unitOfMeasure": "Cases", "unitSize": 6},
         "isBackOrderAllowed": True, "netCost": _m("10"), "listPrice": _m("20")},
    ]
    return {"purchaseOrderNumber": num, "purchaseOrderState": state,
            "orderDetails": {"purchaseOrderDate": date, "purchaseOrderType": "RegularOrder",
                             "purchaseOrderStateChangedDate": date,
                             "sellingParty": {"partyId": "VENDOR1"},
                             "shipToParty": {"partyId": "FC01"},
                             "shipWindow": "2026-11-25T07:00:00Z--2026-12-02T10:00:00Z",
                             "items": items}}


def status(num, current=8, original=24, accepted=24, received=24, detail_only=False):
    ack = {"confirmationStatus": "ACCEPTED",
           "acknowledgementStatusDetails": [
               {"acceptedQuantity": {"amount": accepted}, "rejectedQuantity": {"amount": 0}}]}
    if not detail_only:
        ack["acceptedQuantity"] = {"amount": accepted}
    return {"purchaseOrderNumber": num, "purchaseOrderStatus": "CLOSED",
            "lastUpdatedDate": "2026-11-29T07:08:17Z",
            "itemStatus": [{
                "itemSequenceNumber": "1", "buyerProductIdentifier": "B01",
                "orderedQuantity": {
                    "orderedQuantity": {"amount": current, "unitOfMeasure": "Eaches"},
                    "orderedQuantityDetails": [
                        {"orderedQuantity": {"amount": original}},
                        {"orderedQuantity": {"amount": original},
                         "cancelledQuantity": {"amount": original - current}}]},
                "acknowledgementStatus": ack,
                "receivingStatus": {"receiveStatus": "RECEIVED",
                                    "receivedQuantity": {"amount": received},
                                    "lastReceiveDate": "2026-09-01T12:25:15.898Z"}}]}


def mem():
    conn = sqlite3.connect(":memory:")
    po.ensure_schema(conn)
    return conn


class ShapeTests(unittest.TestCase):
    def test_po_rows(self):
        header, items = po.po_rows(order("PO1"), "now")
        self.assertEqual((header["ship_window_start"], header["ship_window_end"]),
                         ("2026-11-25T07:00:00Z", "2026-12-02T10:00:00Z"))
        self.assertIsNone(header["delivery_window_start"])
        self.assertEqual(header["item_count"], 2)
        self.assertEqual(header["ordered_eaches"], 12 + 12)           # 2 cases x 6
        self.assertEqual(header["ordered_net_cost"], round(12 * 25.16 + 2 * 10, 2))
        self.assertEqual((header["ship_to_party_id"], header["currency"]), ("FC01", "USD"))
        self.assertEqual((items[1]["ordered_eaches"], items[1]["back_order_allowed"]), (12, 1))

    def test_mixed_currency_raises(self):
        o = order("PO1")
        o["orderDetails"]["items"][1]["netCost"]["currencyCode"] = "CAD"
        with self.assertRaises(ValueError):
            po.po_rows(o, "now")

    def test_status_rows_keep_original_current_and_cancelled(self):
        r = po.status_rows(status("PO1"), "now")[0]
        self.assertEqual((r["original_ordered_quantity"], r["ordered_quantity"],
                          r["cancelled_quantity"]), (24, 8, 16))
        self.assertEqual((r["accepted_quantity"], r["received_quantity"], r["po_status"]),
                         (24, 24, "CLOSED"))

    def test_accepted_falls_back_to_detail_rows(self):
        r = po.status_rows(status("PO1", accepted=7, detail_only=True), "now")[0]
        self.assertEqual((r["accepted_quantity"], r["rejected_quantity"]), (7, 0))


class PagingTests(unittest.TestCase):
    def test_follows_next_token_and_resends_filters(self):
        pages = [{"payload": {"orders": [1, 2], "pagination": {"nextToken": "t1"}}},
                 {"payload": {"orders": [3]}}]
        calls = []

        def get(path, params):
            calls.append(dict(params))
            return pages[len(calls) - 1]

        out, n = po.fetch_all("/p", "orders", {"createdAfter": "a"}, get)
        self.assertEqual((out, n), ([1, 2, 3], 2))
        self.assertEqual(calls[1]["nextToken"], "t1")
        self.assertEqual(calls[1]["createdAfter"], "a")
        self.assertEqual(calls[0]["limit"], po.PAGE_LIMIT)

    def test_runaway_paging_raises_instead_of_truncating(self):
        with mock.patch.object(po, "MAX_PAGES", 3):
            with self.assertRaises(RuntimeError):
                po.fetch_all("/p", "orders", {},
                             lambda p, q: {"payload": {"orders": [1],
                                                       "pagination": {"nextToken": "x"}}})


class FakeApi:
    def __init__(self, created=(), changed=(), single=None, statuses=()):
        self.created, self.changed = list(created), list(changed)
        self.single = single or {}
        self.statuses = list(statuses)
        self.paths = []

    def __call__(self, path, params):
        self.paths.append((path, dict(params or {})))
        if path.endswith("/purchaseOrders"):
            key = self.created if "createdAfter" in params else self.changed
            return {"payload": {"orders": key}}
        if path.endswith("/purchaseOrdersStatus"):
            return {"payload": {"ordersStatus": self.statuses}}
        num = path.rsplit("/", 1)[1]
        return {"payload": self.single.get(num)}


class RunTests(unittest.TestCase):
    S = datetime(2026, 10, 1, tzinfo=timezone.utc)
    E = datetime(2026, 11, 30, tzinfo=timezone.utc)

    def test_three_passes_dedupe_and_coverage(self):
        conn = mem()
        api = FakeApi(created=[order("PO1"), order("PO2")],
                      changed=[order("PO2"), order("PO3")],
                      statuses=[status("PO1")])
        out = po.run(conn, self.S, self.E, "t1", get=api)
        self.assertEqual((out["orders"], out["refreshed"], out["statuses"]), (3, 0, 1))
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM amazon_vendor_po").fetchone()[0], 3)
        cov = conn.execute("SELECT endpoint, filter_kind, orders_returned FROM "
                           "amazon_vendor_po_coverage ORDER BY 1, 2").fetchall()
        self.assertIn(("purchaseOrders", "created", 2), cov)
        self.assertIn(("purchaseOrders", "changed", 1), cov)       # PO2 already seen
        self.assertIn(("purchaseOrdersStatus", "updated", 1), cov)
        self.assertEqual(api.paths[0][1]["createdAfter"], "2026-10-01T00:00:00Z")

    def test_open_po_outside_the_window_is_refetched_by_number(self):
        conn = mem()
        po.store_orders(conn, [order("OLD", state="Acknowledged"),
                               order("DONE", state="Closed")], "t0")
        api = FakeApi(single={"OLD": order("OLD", state="Closed")})
        out = po.run(conn, self.S, self.E, "t1", get=api)
        self.assertEqual(out["refreshed"], 1)
        fetched = [p for p, _ in api.paths if p.endswith("/OLD") or p.endswith("/DONE")]
        self.assertEqual(fetched, ["/vendor/orders/v1/purchaseOrders/OLD"])
        state, first, synced = conn.execute(
            "SELECT purchase_order_state, first_seen_at, synced_at FROM amazon_vendor_po "
            "WHERE purchase_order_number='OLD'").fetchone()
        self.assertEqual((state, first, synced), ("Closed", "t0", "t1"))

    def test_an_amended_po_drops_a_removed_line(self):
        conn = mem()
        po.store_orders(conn, [order("PO1")], "t0")
        one_line = order("PO1")
        one_line["orderDetails"]["items"] = one_line["orderDetails"]["items"][:1]
        po.store_orders(conn, [one_line], "t1")
        self.assertEqual(conn.execute(
            "SELECT COUNT(*) FROM amazon_vendor_po_items").fetchone()[0], 1)

    def test_empty_answer_is_degraded(self):
        conn = mem()
        out = po.run(conn, self.S, self.E, "t", get=FakeApi())
        self.assertEqual(po.run_status(out), "degraded")

    def test_schema_migrates_a_column_added_later(self):
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE amazon_vendor_po_item_status (purchase_order_number TEXT "
                     "NOT NULL, item_sequence_number TEXT NOT NULL, synced_at TEXT NOT NULL, "
                     "PRIMARY KEY (purchase_order_number, item_sequence_number))")
        po.ensure_schema(conn)
        po.ensure_schema(conn)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(amazon_vendor_po_item_status)")}
        self.assertTrue({"original_ordered_quantity", "cancelled_quantity"} <= cols)


class MainTests(unittest.TestCase):
    def test_dry_run_makes_no_po_calls_and_writes_nothing(self):
        with mock.patch.dict("os.environ", ENV), \
                mock.patch.object(av, "access_token", return_value="AT"), \
                mock.patch.object(av, "get_json") as get, \
                mock.patch.object(po.warehouse_db, "init_db") as init, \
                mock.patch.object(po.warehouse_db, "log_sync") as log:
            self.assertEqual(po.main(["--dry-run"]), 0)
        get.assert_not_called()
        init.assert_not_called()
        log.assert_not_called()

    def test_missing_token_exits_nonzero(self):
        env = {k: v for k, v in ENV.items() if k != "SPAPI_VENDOR_REFRESH_TOKEN"}
        with mock.patch.dict("os.environ", env, clear=True):
            self.assertEqual(po.main([]), 1)


if __name__ == "__main__":
    unittest.main()
