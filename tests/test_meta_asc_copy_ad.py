"""Tests for meta_asc_copy_ad.py (hermetic: no network, no credentials)."""
from __future__ import annotations

import copy
import unittest
from unittest import mock

import meta_asc_copy_ad as ca


def source_creative() -> dict:
    return {
        "object_story_spec": {"page_id": "1", "template_data": {"message": "old", "name": "{{product.name}}"}},
        "asset_feed_spec": {"bodies": [{"text": "old"}], "call_to_action_types": ["SHOP_NOW"]},
        "degrees_of_freedom_spec": {"creative_features_spec": {}},
        "url_tags": "utm_source=fb",
        "product_set_id": "1000000000003",
    }


class BuildCreativeTests(unittest.TestCase):
    def test_swaps_text_and_keeps_the_rest(self):
        src = source_creative()
        before = copy.deepcopy(src)
        c = ca.build_creative(src, "Voice v1", ["A", "B"])
        self.assertEqual(c["object_story_spec"]["template_data"]["message"], "A")
        self.assertEqual(c["asset_feed_spec"]["bodies"], [{"text": "A"}, {"text": "B"}])
        self.assertEqual(c["asset_feed_spec"]["call_to_action_types"], ["SHOP_NOW"])
        self.assertEqual(c["product_set_id"], "1000000000003")
        self.assertEqual(c["url_tags"], "utm_source=fb")
        self.assertTrue(c["name"].endswith("Voice v1"))
        self.assertEqual(src, before, "source creative must not be mutated")

    def test_missing_optional_fields_are_omitted_not_null(self):
        src = source_creative()
        del src["url_tags"], src["degrees_of_freedom_spec"]
        c = ca.build_creative(src, "x", ["A"])
        self.assertNotIn("url_tags", c)
        self.assertNotIn("degrees_of_freedom_spec", c)

    def test_rejects_non_catalog_ad(self):
        for src in ({}, {"product_set_id": "1", "object_story_spec": {}},
                    {"object_story_spec": {"template_data": {}}}):
            with self.assertRaises(ValueError):
                ca.build_creative(src, "x", ["A"])


class NameTakenTests(unittest.TestCase):
    def test_live_duplicate_blocks_but_archived_does_not(self):
        ads = [{"name": "A", "effective_status": "ACTIVE"}, {"name": "B", "effective_status": "ARCHIVED"}]
        self.assertTrue(ca.name_taken(ads, "A"))
        self.assertFalse(ca.name_taken(ads, "B"))
        self.assertFalse(ca.name_taken(ads, "C"))


class MainTests(unittest.TestCase):
    def _run(self, argv, ads=()):
        responses = [mock.Mock(json=lambda: {"creative": source_creative()}),
                     mock.Mock(json=lambda: {"data": list(ads)})]
        with mock.patch.dict("os.environ", {"META_ACCESS_TOKEN": "t", "META_AD_ACCOUNT_ID": "1234567890"}), \
                mock.patch.object(ca.requests, "get", side_effect=responses), \
                mock.patch.object(ca.m, "_post") as post:
            ca.main(argv)
        return post

    BASE = ["--source-ad-id", "1", "--adset-id", "2", "--name", "N", "--body", "A"]

    def test_dry_run_by_default_and_ad_is_paused(self):
        post = self._run(self.BASE)
        obj, payload, execute = post.call_args.args
        self.assertEqual(obj, "act_1234567890/ads")
        self.assertEqual(payload["status"], "PAUSED")
        self.assertFalse(execute)

    def test_execute_flag_passes_through(self):
        self.assertTrue(self._run(self.BASE + ["--execute"]).call_args.args[2])

    def test_duplicate_name_exits_without_post(self):
        with self.assertRaises(SystemExit):
            self._run(self.BASE, ads=[{"name": "N", "effective_status": "PAUSED"}])

    def test_too_many_bodies(self):
        argv = self.BASE[:6] + sum((["--body", str(i)] for i in range(6)), [])
        with self.assertRaises(SystemExit):
            ca.main(argv)


if __name__ == "__main__":
    unittest.main()
