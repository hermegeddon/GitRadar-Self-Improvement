"""Read-only eligibility against synthetic histories and dated lists only."""

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from learn_harness import load_learn, write_daily


class DiscoveryLearningTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.events = []
        self.learn = load_learn(self)
        self.radar = SimpleNamespace(
            read_outcomes=lambda: self.events,
            OUTCOMES_FILE=str(self.root / "outcomes.json"),
            SETTINGS={"index.radar_lists_dir": str(self.root), "output.file_prefix": "custom",
                      "learning.min_marks": 80})

    def mark(self, repo, state="useful", source="studio", **fields):
        self.events.append({"finding": repo, "state": state, "source": source,
                            "first_at": "2026-12-07T12:00:00Z", **fields})

    def test_latest_explicit_binary_verdict_per_repo(self):
        self.mark("A/Tool", last_at="2026-12-07T15:00:00+02:00")
        self.mark("a/tool", "irrelevant", "idea-check", last_at="2026-12-07T12:30:00Z")
        self.mark("a/tool", "tried", last_at="2026-12-08T10:00:00Z")
        self.mark("a/tool", "irrelevant", "import", last_at="2026-12-09T10:00:00Z")
        self.mark("b/legacy", "irrelevant", "idea-check")
        self.mark("c/unrated", "tried")
        self.assertEqual(self.learn.real_marks(self.radar), [
            {"repo": "b/legacy", "label": 0, "at": "2026-12-07T12:00:00Z"},
            {"repo": "a/tool", "label": 1, "at": "2026-12-07T15:00:00+02:00"}])

    def test_saved_ranking_is_context_only_for_explicit_marks(self):
        names = [f"a/r{i}" for i in range(301)]
        write_daily(self.root, "2026-12-07", names, prefix="custom")
        self.mark("a/r300")
        self.mark("a/r299", "tried")
        self.mark("a/missing")
        real, joined, lost = self.learn.gather(self.radar)
        self.assertEqual((len(real), lost), (2, 1))
        self.assertEqual([(j["repo"], j["position"]) for j in joined], [("a/r300", 300)])
        self.assertEqual(self.learn.read_impressions(self.radar), [])

    def test_legacy_daily_files_alongside_configured_prefix(self):
        for prefix in ("custom", "gitradar", "github-radar"):
            write_daily(self.root, "2026-12-06", [f"a/{prefix}"], prefix=prefix)
            self.mark(f"a/{prefix}")
        self.assertEqual(self.learn.gather(self.radar)[2], 0)

    def test_daily_header_time_prevents_future_joins_and_preserves_prior_evidence(self):
        write_daily(self.root, "2026-12-06", ["a/prior"], prefix="custom")
        path = Path(write_daily(self.root, "2026-12-07", ["a/prior", "a/future"], prefix="custom"))
        path.write_text(path.read_text().replace("invented header", "07/12/2026 12:01 (DAILY)"))
        self.mark("a/prior")
        self.mark("a/future")
        _, joined, lost = self.learn.gather(self.radar)
        self.assertEqual((lost, [j["list"]["day"] for j in joined]), (1, ["2026-12-06"]))

    def test_manifest_supplies_subminute_time_for_daily_list(self):
        path = Path(write_daily(self.root, "2026-12-07", ["a/tool"], prefix="custom"))
        path.write_text(path.read_text().replace("invented header", "07/12/2026 12:00 (DAILY)"))
        path.with_name("custom-manifest-daily.json").write_text(json.dumps({
            "repos_text": path.name, "collected_at": "2026-12-07T12:00:23Z"}))
        self.mark("a/tool")
        self.assertEqual(self.learn.gather(self.radar)[2], 1)
        self.mark("a/tool", last_at="2026-12-07T12:00:24Z")
        self.assertEqual(self.learn.gather(self.radar)[2], 0)

    def test_summary_is_private_read_only_and_uses_eligibility_gates(self):
        self.mark("private/project", note="private note")
        write_daily(self.root, "2026-12-07", ["private/project"], prefix="custom")
        before = list(self.root.rglob("*"))
        report = self.learn.learning_summary(self.radar)
        self.assertEqual(list(self.root.rglob("*")), before)
        self.assertNotIn("private", json.dumps(report))
        self.assertEqual((report["usable"], report["useful"], report["not_useful"]), (1, 1, 0))
        self.assertEqual((report["min_marks"], report["min_each_class"]), (80, 25))
        self.assertFalse(report["ready"])
        self.assertEqual(report["reasons"], ["marks", "classes", "slice"])

    def test_revisions_cannot_hide_bulk_writes_from_the_gate(self):
        for i in range(10):
            self.mark(f"a/r{i}", last_at=f"2026-12-07T13:{i:02}:00Z")
            self.mark(f"a/r{i}", "irrelevant", first_at=f"2026-12-07T14:{i:02}:00Z")
        report = self.learn.learning_summary(self.radar)
        self.assertEqual(report["real"], 10)
        self.assertIn("bulk", report["reasons"])

    def test_daily_row_badges_do_not_change_the_rank(self):
        path = Path(write_daily(self.root, "2026-12-07", ["a/new", "a/tool"], prefix="custom"))
        path.write_text(path.read_text().replace("[REPO] a/new", "[NEW FIND] [REPO] a/new"))
        self.mark("a/tool")
        self.assertEqual(self.learn.gather(self.radar)[1][0]["position"], 1)

    def test_plain_legacy_weekly_report_is_not_daily_evidence(self):
        path = Path(write_daily(self.root, "2026-12-07", ["a/weekly"], daily=False))
        path.write_text(path.read_text().replace("invented header", "07/12/2026 10:00 (WEEKLY)"))
        self.mark("a/weekly")
        self.assertEqual(self.learn.gather(self.radar)[2], 1)

    def test_previous_same_day_daily_copy_but_not_same_minute_mirror(self):
        primary = Path(write_daily(self.root, "2026-12-07", ["a/tool"], prefix="custom"))
        primary.write_text(primary.read_text().replace("invented header", "07/12/2026 12:00 (DAILY)"))
        primary.with_name("custom-manifest-daily.json").write_text(json.dumps({
            "repos_text": primary.name, "collected_at": "2026-12-07T12:00:23Z"}))
        earlier = primary.with_name("custom-repos.txt")
        earlier.write_text(primary.read_text())
        self.mark("a/tool")
        self.assertEqual(self.learn.gather(self.radar)[2], 1)
        earlier.write_text(primary.read_text().replace("12:00", "11:15"))
        self.assertEqual(self.learn.gather(self.radar)[2], 0)

    def test_generation_time_can_be_later_than_collection(self):
        path = Path(write_daily(self.root, "2026-12-07", ["a/tool"], prefix="custom"))
        path.with_name("custom-manifest-daily.json").write_text(json.dumps({
            "repos_text": path.name, "collected_at": "2026-12-07T11:59:59Z",
            "generation": "20261207T120001000001Z-daily-deadbeef"}))
        self.mark("a/tool")
        self.assertEqual(self.learn.gather(self.radar)[2], 1)
