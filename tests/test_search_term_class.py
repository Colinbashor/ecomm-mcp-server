"""warehouse/search_term_class.py: one rule set for Python and AMC SQL."""
from __future__ import annotations

import re
import unittest

from warehouse import search_term_class as stc


class ClassifyTests(unittest.TestCase):
    def test_classes(self) -> None:
        own = stc.rules()["own_asins"][0]
        cases = {
            None: "no_search_term", "  ": "no_search_term",
            own.lower(): "own_asin", "b0zzzzzzzz": "other_asin",
            "acme trail shoes": "brand", "acmee": "brand", "acme outdoors": "brand",
            "rivalco shoes": "competitor", "north peak jacket": "competitor",
            "trail shoes": "non_brand", "rain jacket": "non_brand",
        }
        for term, want in cases.items():
            self.assertEqual(stc.classify(term), want, term)

    def test_brand_wins_over_competitor(self) -> None:
        self.assertEqual(stc.classify("acme vs rivalco"), "brand")

    def test_whole_words_only(self) -> None:
        # "acme" inside another word is not the brand; "sco" inside one is not Sco Labs.
        self.assertEqual(stc.classify("pacmen toys"), "non_brand")
        self.assertEqual(stc.classify("disco lights"), "non_brand")


class CompetitorBrandTests(unittest.TestCase):
    def test_names(self) -> None:
        self.assertEqual(stc.competitor_brand("rival co boots"), "Rivalco")
        self.assertEqual(stc.competitor_brand("northpeak tent"), "Northpeak")
        self.assertEqual(stc.competitor_brand("sco socks"), "Sco Labs")

    def test_none_outside_competitor_class(self) -> None:
        self.assertIsNone(stc.competitor_brand("trail shoes"))
        self.assertIsNone(stc.competitor_brand("acme vs northpeak"))   # brand wins
        self.assertIsNone(stc.competitor_brand(None))

    def test_every_pattern_belongs_to_one_name(self) -> None:
        r = stc.rules()
        self.assertEqual(len(stc.competitor_patterns(r)),
                         sum(len(v) for v in r["competitor"].values()))


class SqlTests(unittest.TestCase):
    def test_macro_expands_to_case(self) -> None:
        sql = stc.expand_macros("SELECT {{term_class(customer_search_term)}} AS c FROM t")
        self.assertTrue(sql.startswith("SELECT CASE WHEN customer_search_term IS NULL"))
        self.assertNotIn("{{", sql)

    def test_sql_regexes_match_python(self) -> None:
        # The SQL CASE embeds the same patterns; spot-check them with Python re.
        case = stc.sql_case("x")
        brand_re = re.search(r"RLIKE '([^']*)' THEN 'brand'", case).group(1)
        comp_re = re.search(r"RLIKE '([^']*)' THEN 'competitor'", case).group(1)
        self.assertTrue(re.search(brand_re, "acme boots"))
        self.assertFalse(re.search(brand_re, "pacmen"))
        self.assertTrue(re.search(comp_re, "northpeak tent 2p"))
        self.assertNotIn("\\", case)

    def test_competitor_macro(self) -> None:
        sql = stc.expand_macros("SELECT {{competitor_brand(t)}} AS b")
        self.assertIn("THEN 'Rivalco'", sql)
        self.assertIn("<> 'competitor' THEN NULL", sql)
        self.assertNotIn("{{", sql)

    def test_rules_are_safe_for_sql(self) -> None:
        r = stc.rules()
        for w in r["brand"] + stc.competitor_patterns(r) + list(r["competitor"]):
            self.assertNotIn("'", w)
        self.assertTrue(r["own_asins"])


class LocalRulesTests(unittest.TestCase):
    def test_missing_rules_file_names_the_example(self) -> None:
        from pathlib import Path
        from unittest.mock import patch
        with patch.object(stc, "RULES_PATH", Path("does-not-exist.json")):
            stc.rules.cache_clear()
            with self.assertRaises(FileNotFoundError) as cm:
                stc.rules()
        self.assertIn("search_term_classes.example.json", str(cm.exception))

    def test_example_file_is_valid_rules(self) -> None:
        from unittest.mock import patch
        with patch.object(stc, "RULES_PATH", stc.EXAMPLE_PATH):
            stc.rules.cache_clear()
            self.assertEqual(stc.classify("acme boots"), "brand")
            self.assertEqual(stc.competitor_brand("rivalco boots"), "Rivalco")

    def test_brand_group_uses_brand_name(self) -> None:
        self.assertEqual(stc.brand_group("ACME Outdoors"), ("Acme", "own"))
        self.assertEqual(stc.brand_group("North Peak"), ("Northpeak", "competitor"))
        self.assertEqual(stc.brand_group("Somebody Else"), ("Somebody Else", "other"))
        self.assertEqual(stc.brand_group(None), (None, "unknown"))


if __name__ == "__main__":
    unittest.main()
