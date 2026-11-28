"""Tests for google_ads_pmax_images.py (hermetic: no credentials, no network)."""
from __future__ import annotations

import argparse
import struct
import tempfile
import unittest
from pathlib import Path

import google_ads_pmax_images as pi


def make_png(w: int, h: int) -> bytes:
    return (b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR"
            + struct.pack(">II", w, h) + b"\x08\x02\x00\x00\x00")


def make_jpeg(w: int, h: int) -> bytes:
    app0 = b"\xff\xe0" + struct.pack(">H", 16) + b"JFIF\x00" + b"\x00" * 9
    sof = b"\xff\xc0" + struct.pack(">H", 11) + b"\x08" + struct.pack(">HH", h, w) + b"\x01\x01\x11\x00"
    return b"\xff\xd8" + app0 + sof


class ClassifyTests(unittest.TestCase):
    def test_ratios_map_to_fields(self):
        self.assertEqual(pi.classify(1200, 628), "MARKETING_IMAGE")
        self.assertEqual(pi.classify(1200, 1200), "SQUARE_MARKETING_IMAGE")
        self.assertEqual(pi.classify(960, 1200), "PORTRAIT_MARKETING_IMAGE")

    def test_other_ratio_or_too_small_is_none(self):
        self.assertIsNone(pi.classify(1000, 500))
        self.assertIsNone(pi.classify(200, 200))
        self.assertIsNone(pi.classify(0, 0))


class SizeParsingTests(unittest.TestCase):
    def test_png_and_jpeg_sizes(self):
        self.assertEqual(pi.png_size(make_png(640, 480)), (640, 480))
        self.assertEqual(pi.jpeg_size(make_jpeg(1200, 628)), (1200, 628))

    def test_bad_data_raises(self):
        with self.assertRaises(ValueError):
            pi.png_size(b"not a png at all, padding" * 2)
        with self.assertRaises(ValueError):
            pi.jpeg_size(b"\xff\xd8\x00\x00")


class PlanFilesTests(unittest.TestCase):
    def test_plan_and_skips(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            (d / "sq.png").write_bytes(make_png(1000, 1000))
            (d / "wide.jpg").write_bytes(make_jpeg(1200, 628))
            (d / "odd.png").write_bytes(make_png(1000, 300))
            (d / "bad.jpg").write_bytes(b"\xff\xd8junk")
            plan, skipped = pi.plan_files([str(d / n) for n in ("sq.png", "wide.jpg", "odd.png", "bad.jpg")])
        self.assertEqual([p[4] for p in plan], ["SQUARE_MARKETING_IMAGE", "MARKETING_IMAGE"])
        self.assertEqual(len(skipped), 2)
        self.assertTrue(any("odd.png" in s for s in skipped))
        self.assertTrue(any("bad.jpg" in s and "unreadable" in s for s in skipped))

    def test_oversize_skipped(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "big.png"
            f.write_bytes(make_png(1000, 1000) + b"\x00" * pi.MAX_BYTES)
            plan, skipped = pi.plan_files([str(f)])
        self.assertEqual(plan, [])
        self.assertIn("over 5MB", skipped[0])


class CapTests(unittest.TestCase):
    def test_cap_counts_all_three_fields_together(self):
        existing = {"MARKETING_IMAGE": 10, "SQUARE_MARKETING_IMAGE": 8, "LOGO": 5}
        self.assertEqual(pi.over_cap(existing, 2), 0)
        self.assertEqual(pi.over_cap(existing, 5), 3)


class ArgTests(unittest.TestCase):
    def test_asset_spec(self):
        self.assertEqual(pi.parse_asset_spec("2000000000001:SQUARE_MARKETING_IMAGE"),
                         ("2000000000001", "SQUARE_MARKETING_IMAGE"))
        for bad in ("abc:MARKETING_IMAGE", "123", "123:LOGO"):
            with self.assertRaises(argparse.ArgumentTypeError):
                pi.parse_asset_spec(bad)

    def test_add_and_remove_default_to_dry_run(self):
        p = pi.build_parser()
        self.assertFalse(p.parse_args(["add", "--asset-group-id", "1", "--dir", "x"]).execute)
        self.assertFalse(p.parse_args(
            ["remove", "--asset-group-id", "1", "--asset", "5:MARKETING_IMAGE"]).execute)


if __name__ == "__main__":
    unittest.main()
