"""Suite-wide setup.

warehouse/search_term_classes.json is each deployment's own (gitignored) brand
and competitor list, so the tests never read it: they classify against the
fictional rules in tests/search_term_classes.test.json instead.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from warehouse import search_term_class as stc

TEST_RULES = Path(__file__).with_name("search_term_classes.test.json")


@pytest.fixture(autouse=True)
def _test_search_term_rules(monkeypatch):
    monkeypatch.setattr(stc, "RULES_PATH", TEST_RULES)
    stc.rules.cache_clear()
    yield
    stc.rules.cache_clear()
