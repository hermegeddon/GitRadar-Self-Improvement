"""Integration checks for transient Studio and Index readings."""

import importlib.util
import json
import tempfile
import unittest
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

# Direct unittest module paths do not put the sibling harnesses on sys.path.
if __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from learn_harness import LearnCase
from test_gitradar import ROOT
from test_studio import StudioCase

sys.path.insert(0, str(ROOT / "scripts"))
from gitradar_display import DisplayData
from gitradar_local_installs import scan_local_installs, write_installs_cache
from gitradar_signals_core import SCHEMA_VERSION, open_writer, record_weekly


def seed_display(folder):
    now = datetime.now(timezone.utc).isoformat()
    with closing(open_writer(folder / "repo-signals.sqlite")) as db:
        db.executemany("""
            INSERT INTO repo_signals
            (repo_norm, vitality_tier, vitality_checked_at, readiness_score, relevance_score,
             platform_fit, buy_in, caution_flags_json, activity_kind, star_farm_penalty)
            VALUES (?, ?, ?, ?, 70, ?, ?, ?, ?, 2)""", [
            ("owner/repo1", "active", now, 50, "windows-ok", "paid-api", "[]", "new"),
            ("owner/repo2", "maintained", now, 80, "linux-or-wsl", "hardware",
             '["sparse-tree"]', "substantive_update"),
            ("owner/repo3", "active", "2000-01-01", 99, None, None, None, "minor_or_code_push"),
        ])
        record_weekly(db, "sample", ["owner/repo1", "owner/repo2", "owner/repo3"], now)
        db.commit()
    cache = scan_local_installs([])
    cache["repos"] = {
        "owner/repo1": {"status": "installed", "source_kind": "git_remote", "count": 1},
        "owner/repo2": {"status": "cloned", "source_kind": "git_remote", "count": 1},
    }
    cache["overlaps"] = {"repo3": {"source_kind": "directory_name", "count": 1}}
    cache["stats"].update(installed=1, cloned=1, overlaps=1)
    write_installs_cache(folder / "local-installs.json", cache)


class DisplayDataTests(unittest.TestCase):
    def test_subjects_include_incoming_and_outgoing_relations(self):
        import gitradar_signals_core as core
        with tempfile.TemporaryDirectory() as folder:
            with closing(open_writer(Path(folder) / "repo-signals.sqlite")) as db, db:
                core.replace_repo_subjects(db, "a/b", "head", [
                    dict(subdir=x, kind="skill", manifest_path=x + "/SKILL.md") for x in "xy"], "now")
                core.upsert_family(db, "a/b", "rubric", {"rubric_total": 8})
                core.upsert_subject_relation(db, "a/b::x", "a/b::y", "substitutes", provenance="detected_pointer")
                core.upsert_subject_relation(db, "a/b", "a/c", "substitutes", provenance="human_curated")
            fields = DisplayData({}, folder).fields("A/B")
            self.assertEqual((fields["rubric_total"], fields["subjects_count"]), (8, 2))
            self.assertEqual([len(s["relations"]) for s in fields["subjects"]], [1, 1])
            self.assertEqual(fields["repo_relations"][0]["target_key"], "a/c")

    def test_read_only_v1_projection_never_migrates_on_read(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "repo-signals.sqlite"
            with closing(sqlite3.connect(path)) as db:
                db.executescript("""PRAGMA user_version=1;
                    CREATE TABLE repo_signals (repo_norm TEXT, vitality_tier TEXT);
                    INSERT INTO repo_signals VALUES ('owner/repo', 'active');""")
            before = path.read_bytes()
            display = DisplayData({}, root)
            row = display.fields("Owner/Repo")
            self.assertEqual(row["vitality_tier"], "active")
            self.assertEqual(row["star_farm_penalty"], 0.0)
            self.assertIsNone(row["lineage_kind"])
            self.assertEqual(path.read_bytes(), before)

    def test_error_only_upstream_preserves_rename_metadata_without_rescoring(self):
        with tempfile.TemporaryDirectory() as root:
            display = DisplayData({}, root)
            display.signals["new/tool"] = {"overview_error": "unavailable"}
            row = dict(full_name="Old/Tool", lineage_kind="renamed_or_transferred", canonical_repo="new/tool",
                       description="Original", score=96, classification="ADOPT", why="Good match")
            card = display.canonical_row(row, scorer_fn=lambda _: self.fail("scored missing metadata"))
            for key in ("description", "score", "classification", "why"):
                self.assertEqual(card[key], row[key])
            clone = display.canonical_row(dict(row, lineage_kind="shadow_clone"))
            self.assertEqual(clone["description"], "")
            self.assertIsNone(clone["score"])

    def test_synthetic_card_and_missing_upstream_do_not_borrow_clone_metadata(self):
        with tempfile.TemporaryDirectory() as root:
            display = DisplayData({}, root)
            row = dict(full_name="Clone/Repo", description="Copy", lineage_kind="shadow_clone",
                       canonical_repo="source/repo", canonical_display_name="Source/Repo")
            self.assertEqual(display.canonical_row(row)["description"], "")
            renamed = dict(row, lineage_kind="renamed_or_transferred")
            self.assertEqual(display.canonical_row(renamed)["description"], "Copy")
            display.signals["source/repo"] = dict(display_name="Source/Repo", description_text="Original",
                                                  topics_json="broken", fork_count=5)
            card = display.canonical_row(row, scorer_fn=lambda repo: {"score": 42})
            self.assertEqual((card["description"], card["topics"], card["forks"], card["score"]),
                             ("Original", [], 5, 42))
            for kind in ("canonical", "meaningful_fork", "suspected_impersonator", None):
                other = dict(row, lineage_kind=kind)
                self.assertIs(display.canonical_row(other), other)

    def test_only_verified_pages_match_sidecars(self):
        with tempfile.TemporaryDirectory() as root:
            seed_display(Path(root))
            display = DisplayData({}, root)
            pages = [{"slug": "owner-repo1", "repo": None}, {"slug": "alias", "repo": "Owner/Repo1"}]
            unknown, exact = display.pages(pages)
            self.assertIsNone(unknown["weekly_activity"])
            self.assertIsNone(unknown["install_status"])
            self.assertEqual(exact["weekly_activity"]["activity_kind"], "new")
            self.assertEqual(exact["install_status"], "installed")
            self.assertNotIn("install_status", pages[1])


@unittest.skipUnless(importlib.util.find_spec("fcntl"), "discovery and Studio require fcntl")
class StudioDisplayTests(StudioCase):
    def test_cached_pages_are_immutable_and_readings_follow_external_updates(self):
        library = Path(self.library)
        (library / "owner-repo2.md").write_text("---\ntitle: A slug only\n---\n")
        (library / "friendly.md").write_text("---\ntitle: Friendly\nupstream_url: https://github.com/Owner/Repo2\n---\n")
        first = self.studio.data()
        cached = self.studio.library.value
        self.assertTrue(first["localInstalls"]["missing"])
        seed_display(Path(self.data))
        data = self.studio.data()
        self.assertIs(cached, self.studio.library.value)
        self.assertTrue(all("install_status" not in page for page in cached["pages"]))
        self.assertTrue(all(page["install_status"] is None for page in first["library"]))
        pages = {p["slug"]: p for p in data["library"]}
        self.assertIsNone(pages["owner-repo2"]["repo"])
        self.assertIsNone(pages["owner-repo2"]["install_status"])
        self.assertEqual(pages["friendly"]["install_status"], "cloned")
        self.assertEqual(pages["friendly"]["caution_flags"], ["sparse-tree"])
        self.assertEqual(pages["owner-repo1"]["caution_flags"], [])
        find = next(r for r in data["finds"][data["today"]] if r["full_name"] == "owner/repo1")
        self.assertEqual(find["weekly_activity"]["activity_kind"], "new")
        self.assertEqual(find["install_source"], "git_remote")
        self.assertEqual(find["readiness_score"], 50)
        self.assertEqual(self.studio.library_search("friendly")[0]["repo"], "owner/repo2")

    def test_separate_radar_paths_and_malformed_flags(self):
        folder = Path(self.root) / "daily"
        seed_display(folder)
        with closing(sqlite3.connect(folder / "repo-signals.sqlite")) as db:
            db.execute("UPDATE repo_signals SET caution_flags_json='[1]'")
            db.commit()
        daily = dict(self.radar.SETTINGS, **{"paths.data_dir": str(folder)})
        with patch.object(self.studio, "radar_settings", return_value=daily):
            row = self.studio.library_search("repo1")[0]
            self.assertIsNone(row["caution_flags"])
            self.assertEqual(row["install_status"], "installed")
            self.assertEqual(row["vitality_tier"], "active")

    def test_unserializable_values_and_future_schema_degrade_cleanly(self):
        folder = Path(self.data)
        seed_display(folder)
        with closing(sqlite3.connect(folder / "repo-signals.sqlite")) as db:
            db.execute("UPDATE repo_signals SET platform_fit=x'ff', readiness_score=1e999")
            db.execute("UPDATE weekly_activity SET activity_kind=x'ff'")
            db.commit()
            row = self.studio.library_search("repo1")[0]
            self.assertIsNone(row["platform_fit"])
            self.assertIsNone(row["readiness_score"])
            self.assertIsNone(row["weekly_activity"]["activity_kind"])
            json.dumps(row, allow_nan=False)
            db.execute(f"PRAGMA user_version={SCHEMA_VERSION + 1}")
            row = self.studio.library_search("repo1")[0]
            self.assertIsNone(row["weekly_activity"])
            self.assertIsNone(row["vitality_tier"])
            self.assertEqual(row["install_status"], "installed")

    def test_unavailable_sidecars_are_optional_and_no_database_is_created(self):
        db = Path(self.data) / "repo-signals.sqlite"
        cache = Path(self.data) / "local-installs.json"
        self.studio.data()
        self.assertFalse(db.exists())
        self.assertFalse(cache.exists())
        for content in (b"", b"broken", b'{"schema":2}'):
            db.write_bytes(content)
            cache.write_bytes(content)
            data = self.studio.data()
            self.assertTrue(data["localInstalls"]["missing"])
            for row in data["library"] + data["finds"][data["today"]]:
                for key in ("weekly_activity", "install_status", "vitality_tier", "caution_flags"):
                    self.assertIsNone(row[key])
            self.assertEqual(db.read_bytes(), content)


@unittest.skipUnless(importlib.util.find_spec("fcntl"), "Index requires fcntl")
class IndexDisplayTests(LearnCase):
    def search(self):
        return subprocess.check_output([sys.executable, ROOT / "scripts/gitradar-index.py", "search",
                                        "memory", "--settings", self.settings])

    def test_decomposition_timeout_still_matches_eligible_holdings(self):
        self.repos(["owner/repo1"], sources=json.dumps(["library"]))
        with patch.object(self.module, "DECOMPOSE_DEADLINE", 0):
            answer, _ = self.answer("memory store", extra=["--decompose"])
        result = answer["decomposition"]
        self.assertEqual(result["reason"], "decompose timeout")
        self.assertTrue(any(m["full_name"] == "owner/repo1"
                            for cap in result["sub_capabilities"] for m in cap["matches"]))

    def test_sanity_precedes_learning_and_optional_decomposition(self):
        self.repos(["owner/repo1", "owner/repo2"], sources=json.dumps(["library"]))
        self.radar().set_verdict("owner/repo1", "irrelevant")
        with patch.dict(sys.modules, {"gitradar_decompose": None}):
            plain, _ = self.answer("memory")
        self.assertNotIn("decomposition", plain)
        self.assertEqual(plain["sanity"]["filtered_count"], 1)
        with patch.object(self.module, "learning_hook", wraps=self.module.learning_hook) as learning:
            answer, _ = self.answer("memory", extra=["--decompose"])
        self.assertNotIn("owner/repo1", str(learning.call_args.args[2]["parts"]["already_ours"]["repos"]))
        self.assertNotIn("owner/repo1", str(answer["decomposition"]))
        self.assertIn("decompose", answer["budget"]["phases"])
        self.assertGreaterEqual(len(answer["decomposition"]["sub_capabilities"]), 3)

    def test_search_and_idea_check_decorate_only_matching_hits_after_learning(self):
        self.repos(["owner/repo1"])
        settings = json.loads(Path(self.settings).read_text())
        settings.update(signals={}, local_installs={})
        Path(self.settings).write_text(json.dumps(settings))
        before = Path(self.folder, "index.sqlite").read_bytes()
        bare = b"1. [repo] owner/repo1: >>>memory<<< store\n"
        self.assertEqual(self.search(), bare)
        seed_display(Path(self.data_dir))
        with closing(sqlite3.connect(Path(self.data_dir, "repo-signals.sqlite"))) as db:
            db.execute("""UPDATE repo_signals SET lineage_kind='meaningful_fork', parent_repo='source/tool'
                          WHERE repo_norm='owner/repo1'""")
            db.commit()
        shown = self.search().decode()
        self.assertIn("[lineage_kind: meaningful_fork]", shown)
        self.assertIn("[parent_repo: source/tool]", shown)
        for value in ("active", "windows-ok", "paid-api", "installed", "weekly_activity: new"):
            self.assertIn(value, shown)
        with patch.object(self.module, "learning_hook", wraps=self.module.learning_hook) as learning:
            answer, _ = self.answer("memory")
            self.assertNotIn('"badges"', json.dumps(learning.call_args.args[2]))
        self.assertEqual(answer["parts"]["already_ours"]["repos"][0]["badges"]["install_status"], "installed")
        self.assertIn("[weekly_activity: new]", self.run_main("memory", as_json=False)[1])
        self.assertEqual(Path(self.folder, "index.sqlite").read_bytes(), before)

    def test_unmatched_sidecars_leave_output_unchanged(self):
        self.repos(["other/unmatched"])
        settings = json.loads(Path(self.settings).read_text())
        settings.update(signals={}, local_installs={})
        Path(self.settings).write_text(json.dumps(settings))
        bare = self.search()
        markdown = self.run_main("memory", as_json=False)[1]
        seed_display(Path(self.data_dir))
        self.assertEqual(self.search(), bare)
        self.assertEqual(self.run_main("memory", as_json=False)[1], markdown)
