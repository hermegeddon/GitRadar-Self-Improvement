"""Offline high-end stack scoring and non-destructive archive projection."""
import hashlib
import json
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from test_gitradar import load_module
from test_studio import StudioCase


WHEN = datetime(2026, 12, 10, 12, tzinfo=timezone.utc)
STACK = dict(languages={"python": 40}, frameworks={"web": 35}, topic_bonus=10,
             license_preferences={"MIT": 10}, ecosystem_keywords=["web"], noise_description_keywords=[])


def sample(stars):
    return dict(full_name=f"org/r{stars}", stars=stars, language="Python", topics=["web"],
                created_at="2026-12-09T00:00:00Z", license="MIT", description="Tool",
                html_url=f"https://github.com/org/r{stars}", score_source="config/stack.json",
                score=100.0, classification="ADOPT", why="Original (score 100.0, ADOPT)")


class ScaleTests(unittest.TestCase):
    def setUp(self):
        self.mod = load_module("scale", "scripts/gitradar-score.py", testcase=self)

    def test_no_compression_below_adopt_and_no_stretch_for_small_stacks(self):
        for v in (0, 19.999, 20, 40, 50, 60, 79.995, 80):
            self.assertEqual(self.mod.scale_score(v, 140), v)
        for ceiling in (55, 80, 95, 100):
            self.assertEqual(self.mod.scale_score(ceiling, ceiling), ceiling)
        self.assertEqual(self.mod.scale_score(-1, 100), 0)

    def test_monotone_and_maximum_requires_all_points_even_after_rounding(self):
        self.assertEqual(self.mod.stack_ceiling(STACK), 140)
        self.assertEqual(self.mod.stack_ceiling(dict(STACK, languages={"rust": 50})), 150)
        seq = [round(self.mod.scale_score(i / 100, 140), 2) for i in range(14001)]
        self.assertEqual(seq, sorted(seq))
        self.assertEqual(seq.count(100), 1)
        self.assertEqual(seq[11000], 90)
        self.assertEqual(seq[-1], 100)
        for stars, expected in [(0, 93.33), (99, 96.67), (9998, 99.99), (9999, 100)]:
            self.assertEqual(round(self.mod.compute_score(sample(stars), STACK, as_of=WHEN), 2), expected)

    def test_pipeline_keeps_the_same_labels_and_sorts_by_published_precision(self):
        radar = load_module("range_radar", "scripts/gitradar-discover.py", testcase=self)
        with patch.object(radar._load_score_module(), "load_stack", return_value=STACK):
            rows = radar.score_all([dict(sample(n), created_at=None) for n in (99, 0, 9999)])
        self.assertEqual([r["score"] for r in rows], [95, 91.67, 88.33])
        self.assertTrue(all(r["classification"] == "ADOPT" for r in rows))


class PreviewTests(StudioCase):
    def test_complete_matching_scan_only_and_no_rewrites(self):
        src = Path(self.data) / "discoveries-daily.json"
        folder = Path(self.runs) / "2026-12-10"
        listing = folder / "gitradar-repos-daily.txt"
        manifest = folder / "gitradar-manifest-daily.json"
        rows = [sample(n) for n in (0, 99)]
        def save():
            src.write_text(json.dumps(dict(mode="daily", collected_at=WHEN.isoformat(), repos=rows)))
            listing.write_text("".join(f"[REPO] {row['full_name']} | score:100.0 | classification:ADOPT\n" for row in rows))
            manifest.write_text(json.dumps(dict(mode="daily", status="complete", date=folder.name,
                collected_at=WHEN.isoformat(), repos_listed=2, repos_found=2, repos_text=listing.name,
                discoveries_sha256=hashlib.sha256(src.read_bytes()).hexdigest(),
                repos_text_sha256=hashlib.sha256(listing.read_bytes()).hexdigest())))
        save()
        self.radar.SETTINGS["output.file_prefix"] = "gitradar"
        def read():
            with patch.object(self.radar._load_score_module(), "load_stack", return_value=STACK):
                return self.studio.data()["finds"][folder.name]
        before = [p.read_bytes() for p in (src, listing, manifest)]
        shown = read()
        self.assertEqual([row["score"] for row in shown], [96.67, 93.33])
        self.assertTrue(all(row["original_score"] == 100 for row in shown))
        self.assertIn("96.67", shown[0]["why"])
        self.assertEqual(before, [p.read_bytes() for p in (src, listing, manifest)])
        listing.write_text(listing.read_text() + "\n")
        self.assertEqual(read()[0]["score"], 100)
        save()
        src.write_bytes(src.read_bytes() + b" ")
        self.assertNotIn("original_score", read()[0])
        save()
        manifest.write_text(json.dumps(dict(json.loads(manifest.read_text()), partial=True)))
        self.assertNotIn("original_score", read()[0])
        save()
        project = self.module.projected_scores
        def swap(*args):
            rows[1].update(stars=9999, description="Replacement")
            save()
            return project(*args)
        with patch.object(self.module, "projected_scores", side_effect=swap):
            view = read()
        self.assertEqual((view[0]["stars"], view[0]["score"], view[0]["description"]), (9999, 100, "Replacement"))
        rows[1] = dict(sample(99), score=96.67)
        save()
        self.assertNotIn("original_score", read()[0])
        rows[1] = sample(99)
        rows[1].pop("language")
        save()
        self.assertEqual(read()[0]["score"], 100)
        rows[1] = dict(sample(99), score_source="builtin-keywords")
        save()
        self.assertEqual(read()[0]["score"], 100)
