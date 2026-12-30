"""GitRadar Studio: the local page's server, its live data and every write it makes.

Proved against a throwaway folder that holds the same kinds of files the real install reads: a daily
radar run, run folders, library pages, idea briefs. Writes are proved by reading the files back:
marks through the radar's outcome recorder, the arrangement in the studio file. The idea check is
proved with a stand-in command, so no test reaches GitHub or a model.
"""

import http.client
import io
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import date
import os
import shutil
import stat
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from pathlib import Path

TESTS_DIR = str(Path(__file__).resolve().parent)
if TESTS_DIR not in sys.path:
    sys.path.insert(0, TESTS_DIR)

from test_gitradar import ROOT, load_module

STUDIO = "scripts/gitradar-studio.py"


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)


BRIEF = """# Hermes Prism \u2014 Idea brief

**Product direction:** Contextual visual selection  \n**Status:** Confirmed concept  \n**Prepared:** 2 December 2026

## 1. Product concept

Prism selects what is on screen. It then offers actions.

**Problem:** Information is trapped in apps.

**Positioning:** Unlike Lantern, Prism starts from what you select.

## 9. Competition and risks

Circle to Search and Click to Do do some of this.

Visible content can hold secrets.

| Capability | Interface |
|---|---|
| Capture | `capture_region` |

- Week 1: audit the overlay
- Week 2: build the capture
"""


class StudioCase(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="gitradar-studio-")
        self.addCleanup(shutil.rmtree, self.root, True)
        self.data = os.path.join(self.root, "data")
        self.runs = os.path.join(self.root, "runs")
        self.library = os.path.join(self.root, "wiki", "repos")
        self.ideas = os.path.join(self.root, "ideas")
        repos = [{"full_name": f"owner/repo{n}", "description": f"tool number {n} for agents", "stars": 10 * n,
                  "topics": ["agent"], "score": 100 - n, "classification": "ADOPT", "why": "On mission \u2014 yes.",
                  "created_at": "2026-12-01T00:00:00Z", "pushed_at": "2026-12-09T00:00:00Z"} for n in range(1, 46)]
        write(os.path.join(self.data, "discoveries-daily.json"),
              json.dumps({"collected_at": "2026-12-10T04:34:00Z", "repos": repos}))
        listing = ("**GitHub Radar** · 09/12/2026 04:31\n120 repos · 100 listed · 90 scored · 4 ADOPT · 2 EXTRACT\n"
                   "**Cache:** 50 repos cached · 30 new API finds · 10 from trending\n\n"
                   "[REPO] old/one | stars:5 | lang:Python | score:70 | classification:ADOPT | url:https://github.com/old/one\n"
                   "  Description: an older find\n  Why it matters: it was good\n")
        write(os.path.join(self.runs, "2026-12-09", "github-radar-repos-daily.txt"), listing)
        write(os.path.join(self.runs, "2026-12-09", "github-radar-2026-12-09-0431.html"), "<p>run</p>")
        write(os.path.join(self.runs, "2026-12-10", "github-radar-repos-daily.txt"),
              listing.replace("09/12", "10/12") + "[REPO] owner/repo1 | stars:10 | url:https://github.com/owner/repo1\n"
              "  Description: tool number 1 for agents\n")
        write(os.path.join(self.library, "owner-repo1.md"),
              "---\ntitle: owner/repo1\nupdated: 2026-12-10\ntags: [agent, cli]\nstars: 1,234\n"
              "adoption_status: evaluated\nupstream_url: https://github.com/owner/repo1\n---\n# owner/repo1\n\n"
              "A tool for agents.\n\n**Why it matters:** it helps.\n")
        write(os.path.join(self.library, "Owner-Dup.md"), "---\ntitle: Owner/Dup\n---\nOne.\n")
        write(os.path.join(self.library, "owner-dup.md"), "---\ntitle: owner/dup\n---\nTwo.\n")
        write(os.path.join(self.root, "wiki", "log.md"),
              "## [2026-12-10] ingest | GitRadar daily, 3 new repos\n- stamp 10/12/2026 04:40\n")
        write(os.path.join(self.ideas, "07-hermes-prism-idea.md"), BRIEF)
        write(os.path.join(self.ideas, "05-hermes-lantern-idea.md"), BRIEF.replace("Prism", "Lantern"))
        self.settings_path = os.path.join(self.root, "settings.json")
        with open(ROOT / "config" / "settings.example.json", encoding="utf-8") as handle:
            settings = json.load(handle)
        settings["signals"] = {}
        settings["local_installs"] = {}
        settings["paths"] = {"data_dir": self.data, "output_dir": self.runs}
        settings.setdefault("index", {})["library_dir"] = self.library
        settings["studio"] = {"ideas_dir": self.ideas, "state_path": os.path.join(self.root, "studio.json")}
        settings.setdefault("scoring", {}).setdefault("relevance_words", {})["high"] = ["agent"]
        with open(self.settings_path, "w", encoding="utf-8") as handle:
            json.dump(settings, handle)
        self.module = load_module("studio_probe", STUDIO, argv=[STUDIO, "data", "--settings", self.settings_path],
                                  data_dir=self.data, testcase=self)
        argv = sys.argv
        sys.argv = [STUDIO, "--settings", self.settings_path]
        try:
            self.radar = self.module.load_radar_module()
        finally:
            sys.argv = argv
        self.radar.DATA_DIR = self.data
        self.radar.OUTPUT_DIR = self.runs
        self.radar.OUTCOMES_FILE = os.path.join(self.data, "outcomes.json")
        self.radar.STATE_LOCK_FILE = os.path.join(self.data, ".state.lock")
        self.studio = self.module.Studio(self.radar)

    def seed_landscape(self, offset=0):
        folder = Path(self.data) / "map"
        folder.mkdir(exist_ok=True)
        self.studio.settings.update({"map.dir": str(folder), "dreaming.enabled": False})
        write(os.path.join(self.library, "other.md"), "---\ntitle: owner/repo2\n---\nAnother page.")
        names = ["owner/repo1", "owner/repo2", "old/one", "new/find", "outside/extra"]
        points = [dict(n=name, t=name, s="public description", x=.12 + i * .18, y=.3 + i % 2 * .4,
                       g=[offset + i % 2], src=["library"] if i < 2 else [], nb=[])
                  for i, name in enumerate(names)]
        points[0].update(nb=[[1, .97], [2, .88], [3, .77], [4, .76]], note="private marker")
        points[2]["nb"] = [[0, .88]]
        groups = [dict(id=offset + i, size=len(names[i::2]), cohesion=.8, words=[word], medoid=names[i],
                       at=[points[i]["x"], points[i]["y"]], anchors=names[i::2])
                  for i, word in enumerate(["Sensors", "Charts"])]
        level = dict(count=2, groups=groups, region_sims={f"{offset}:{offset + 1}": .45})
        meta = dict(generated_at=f"2026-12-10T00:00:{offset:02}", embed_model="test", embed_dim=5, twins=[[0, 1, .97]])
        for key, data in (("data", points), ("groups", [level]), ("meta", meta)):
            (folder / f"map-{key}.json").write_text(json.dumps(data), encoding="utf-8")
        if not offset:
            self.studio.mark("owner/repo1", "useful")
        return folder


class DataTests(StudioCase):
    def test_watch_signals_follow_multi_hop_renames_in_both_directions(self):
        from contextlib import closing
        from gitradar_signals_core import open_writer

        with closing(open_writer(Path(self.data, "repo-signals.sqlite"))) as db:
            db.executemany("""INSERT INTO repo_signals (repo_norm, lineage_kind, canonical_repo, readiness_score)
                              VALUES (?, ?, ?, ?)""", [
                # Include a chain longer than the three-hop display limit.
                ("z/start", "renamed_or_transferred", "y/pre", 12),
                ("y/pre", "renamed_or_transferred", "a/old", 25),
                ("a/old", "renamed_or_transferred", "b/mid", 77),
                ("b/mid", "renamed_or_transferred", "c/new", 42),
                ("other/unmarked", "canonical", None, 99),
                ("note/only", "canonical", None, 88),
            ])
            db.commit()
        self.radar.set_outcome_note("note/only", "Keep for later")
        for name in ("c/new", "a/old", "c/new::skills/a", "a/old::skills/a"):
            with self.subTest(name=name):
                self.radar.set_outcome_deferral(name, {})
                data = self.studio.data()
                aliases = ["a/old", "b/mid", "y/pre", "z/start"]
                self.assertEqual(data["renamedAliases"]["c/new"], aliases)
                signals = data["deferredSignals"]
                self.assertEqual(set(signals), {"c/new", *aliases})
                self.assertEqual(signals["a/old"]["readiness_score"], 77)
                self.assertIsNone(signals["c/new"]["readiness_score"])
                self.radar.set_outcome_deferral(name, None)

    def test_old_alias_refreshed_after_current_identity_still_produces_one_card(self):
        from contextlib import closing
        from datetime import datetime, timezone
        from pathlib import Path
        from unittest.mock import Mock
        from test_signals import cli

        current, old = "huhdept/winrust", "lemxy/winrust"
        listing = Path(self.runs, "2026-12-10", "github-radar-repos-daily.txt")
        listing.write_text(f"[REPO] {old} | score:90\n[REPO] {current} | score:89\n")
        db_path = Path(self.data, "repo-signals.sqlite")
        overview = dict(databaseId=1461522454, nameWithOwner="HuhDept/WinRust", createdAt="2020-01-01",
                        pushedAt=None, stargazerCount=20, forkCount=1, isFork=False, isArchived=False,
                        defaultBranchRef=None, licenseInfo=None)
        api = Mock()
        api.graphql.side_effect = lambda query: {"data": {"s0": {"nodes": []}}} if "search(" in query else {
            "data": {"r0": overview}}
        api.readme.return_value = "Tool"
        api.tree.return_value = ([], {"commit_count": 30, "tree_truncated": False, "test_count": 1})
        api.owner.return_value = {"owner_created_at": "2020-01-01", "owner_followers": 10}
        with closing(cli.signals.open_writer(db_path)) as db:
            for day, name in enumerate((current, old), 1):
                now = datetime(2026, 12, day, tzinfo=timezone.utc)
                previous = cli.signals.load_previous(db, stale_after_days=21, as_of=now)
                errors = cli.enrich(db, api, {name: {}}, previous, self.radar.SETTINGS, {}, now, "test", set())
                self.assertEqual(errors, 0)
        rows = cli.signals.read_repo_signals_map(db_path)
        self.assertEqual(rows[old]["canonical_repo"], current)
        self.assertEqual(rows[current]["lineage_kind"], "canonical")
        data = self.studio.data()
        self.assertEqual([f["full_name"].lower() for f in data["finds"][data["today"]]], [current])
        self.assertEqual(data["renamedAliases"], {current: [old]})

    def test_renamed_cross_repo_chains_do_not_supply_aliases_or_descriptions(self):
        from contextlib import closing
        from pathlib import Path
        from gitradar_signals_core import open_writer

        listing = Path(self.runs, "2026-12-10", "github-radar-repos-daily.txt")
        listing.write_text("[REPO] spam/tool | score:90\n  Description: misleading text\n")
        with closing(open_writer(Path(self.data, "repo-signals.sqlite"))) as db:
            for kind in ("trivial_fork", "shadow_clone"):
                db.executemany("""INSERT OR REPLACE INTO repo_signals (repo_norm, lineage_kind, canonical_repo)
                                  VALUES (?, ?, ?)""", [("spam/tool", "renamed_or_transferred", "spam-org/tool"),
                                                       ("spam-org/tool", kind, "legit/tool")])
                db.commit()
                data = self.studio.data()
                card, = data["finds"][data["today"]]
                self.assertEqual((card["full_name"], card["description"]), ("legit/tool", ""))
                self.assertEqual(card["replaced_repos"][0]["lineage_kind"], kind)
                self.assertEqual(data["renamedAliases"], {})

    def test_synthetic_card_scores_date_only_metadata(self):
        score_card = self.module.canonical_scorer(self.radar, {"scoring.engine": "stack"})
        scores = score_card(dict(created="2026-01-01", pushed="2026-01-03", language="Python",
                                 stars=900, topics=["analysis"], description="A data tool", license="MIT"))
        self.assertGreater(scores["score"], 0)
        self.assertIn(scores["classification"], scores["why"])

    def test_lineage_preserves_rank_and_only_aliases_moves_without_mutating_marks(self):
        from pathlib import Path
        from contextlib import closing
        from gitradar_signals_core import open_writer

        listing = Path(self.runs, "2026-12-10", "github-radar-repos-daily.txt")
        listing.write_text("".join(f"[REPO] owner/repo{i} | score:90\n" for i in (1, 5, 2, 3, 4, 1)))
        with closing(open_writer(Path(self.data, "repo-signals.sqlite"))) as db:
            db.executemany("""INSERT INTO repo_signals (repo_norm, lineage_kind, canonical_repo)
                              VALUES (?, ?, ?)""", [
                ("owner/repo1", "trivial_fork", "owner/repo4"),
                ("owner/repo2", "shadow_clone", "owner/repo4"),
                ("owner/repo3", "renamed_or_transferred", "owner/repo4"),
                ("owner/repo5", "suspected_impersonator", None),
                ("past/name", "renamed_or_transferred", "owner/repo4"),
            ])
            db.commit()
        self.radar.set_outcome_note("owner/repo1", "fork note")
        files = [listing, Path(self.data, "discoveries-daily.json"), Path(self.radar.OUTCOMES_FILE)]
        before = [path.read_bytes() for path in files]
        data = self.studio.data()
        cards = data["finds"][data["today"]]
        self.assertEqual([card["full_name"] for card in cards], ["owner/repo4", "owner/repo5"])
        self.assertEqual(cards[0]["description"], "tool number 4 for agents")
        self.assertEqual([r["full_name"] for r in cards[0]["replaced_repos"]],
                         ["owner/repo1", "owner/repo2", "owner/repo3"])
        self.assertEqual(data["renamedAliases"], {"owner/repo4": ["owner/repo3", "past/name"]})
        self.assertNotIn("owner/repo4", data["marks"])
        self.assertEqual(before, [path.read_bytes() for path in files])

    def test_template_slots_in_a_note_and_studio_state_stay_literal(self):
        note = "keep /*JS*/ /*CSS*/ /*DATA*/ /*FONTS*/"
        self.radar.set_outcome_note("owner/repo1", note)
        page = self.module.build_page(self.studio.data(), {"studio": {"title": note}}, "tok")
        data = page.split("window.GR_DATA=", 1)[1].split(";window.GR_ICONS=", 1)[0]
        state = page.split("window.GR_STATE=", 1)[1].split(";window.GR_API=", 1)[0]
        self.assertEqual(json.loads(data)["marks"]["owner/repo1"]["note"], note)
        self.assertEqual(json.loads(state)["studio"]["title"], note)
        self.assertEqual(page.count("// ---- 01-store.js"), 1)

    def test_custom_daily_lists_and_legacy_history_are_complete(self):
        self.radar.SETTINGS["output.file_prefix"] = "custom.1"
        day = os.path.join(self.runs, "2026-12-10")
        write(os.path.join(day, "custom.1-repos-daily.txt"),
              "".join(f"[REPO] owner/repo{i} | score:90\n" for i in range(1, 302)))
        write(os.path.join(day, "custom.1-manifest-daily.json"), '{"status":"complete"}')
        write(os.path.join(day, "custom.1-2026-12-10-0630.html"), "")
        write(os.path.join(self.runs, "2025-11-01", "github-radar-repos.txt"),
              "[REPO] older/tool | stars:1\n")
        data = self.studio.data()
        self.assertEqual(len(data["finds"][data["today"]]), 301)
        self.assertEqual(data["finds"][data["today"]][0]["topics"], ["agent"])
        self.assertEqual(data["finds"]["2025-11-01"][0]["topics"], [])
        self.assertEqual(data["runs"][-1]["started"], "06:30")
        self.assertEqual(data["runs"][-1]["status"], "complete")

    def test_todays_finds_fall_back_to_all_json_rows_without_a_list(self):
        os.unlink(os.path.join(self.runs, "2026-12-10", "github-radar-repos-daily.txt"))
        data = self.studio.data()
        self.assertEqual(data["today"], "2026-12-10")
        self.assertEqual(data["now"], date.today().isoformat())  # the run's day and the real day can differ
        finds = data["finds"]["2026-12-10"]
        self.assertEqual(len(finds), 45)
        self.assertEqual(finds[0]["full_name"], "owner/repo1")
        self.assertNotIn("\u2014", finds[0]["why"])

    def test_unsuitable_custom_list_does_not_hide_legacy_daily(self):
        day = os.path.join(self.runs, "2026-12-09")
        custom = os.path.join(day, "custom-repos.txt")
        write(custom, "Radar (WEEKLY)\n")
        expected = os.path.join(day, "github-radar-repos-daily.txt")
        with self.subTest("weekly"):
            self.assertEqual(self.module.run_list_file(day, "custom"), expected)
        with self.subTest("unreadable"):
            from unittest.mock import patch
            def read(path, **kwargs):
                if path == custom:
                    raise PermissionError(path)
                return open(path, **kwargs)
            with patch.object(self.module, "open", read, create=True):
                self.assertEqual(self.module.run_list_file(day, "custom"), expected)

    def test_legacy_weekly_is_not_a_daily_scan_and_badges_are_supported(self):
        write(os.path.join(self.runs, "2026-12-08", "gitradar-repos.txt"),
              "**GitHub Radar** · 08/12/2026 07:00 (WEEKLY)\n[REPO] old/weekly | stars:5\n")
        write(os.path.join(self.runs, "2026-12-07", "gitradar-repos.txt"),
              "[NEW FIND] [REPO] old/tool | score:95 | url:javascript:invalid\n")
        finds = self.studio.data()["finds"]
        self.assertNotIn("2026-12-08", finds)
        self.assertEqual(finds["2026-12-07"][0]["html_url"], "https://github.com/old/tool")

    def test_invalid_folder_cannot_become_latest_run(self):
        write(os.path.join(self.runs, "9999-99-99", "gitradar-repos.txt"), "[REPO] bad/day\n")
        self.assertNotIn("9999-99-99", self.module.run_days(self.runs))

    def test_earlier_days_come_from_the_run_folders(self):
        data = self.studio.data()
        self.assertEqual([f["full_name"] for f in data["finds"]["2026-12-09"]], ["old/one"])
        run = {r["date"]: r for r in data["runs"]}["2026-12-09"]
        self.assertEqual((run["state"], run["listed"], run["started"]), ("ok", 100, "04:31"))

    def test_the_library_is_read_with_its_duplicates_and_total(self):
        data = self.studio.data()
        self.assertEqual(data["libraryTotal"], 3)
        self.assertEqual(data["duplicates"], [["Owner-Dup", "owner-dup"]])
        page = next(p for p in data["library"] if p["slug"] == "owner-repo1")
        self.assertEqual((page["stars"], page["tags"], page["status"]), (1234, ["agent", "cli"], "evaluated"))
        self.assertEqual(data["refreshes"][0]["added"], 3)

    def test_ideas_are_read_from_the_briefs_folder(self):
        ideas = {i["id"]: i for i in self.studio.data()["ideas"]}
        prism = ideas["prism"]
        self.assertEqual((prism["title"], prism["short"]), ("Hermes Prism", "Prism"))
        self.assertEqual(prism["problem"], "Information is trapped in apps.")
        self.assertEqual(prism["pitch"], "Prism selects what is on screen.")
        self.assertEqual([m["when"] for m in prism["milestones"]], ["Week 1", "Week 2"])
        self.assertEqual(prism["shares"], ["lantern"])
        self.assertIn("<table>", prism["briefHtml"])
        self.assertIn("<code>capture_region</code>", prism["briefHtml"])

    def test_interest_words_are_counted_against_today(self):
        interest = self.studio.data()["interests"][0]
        self.assertEqual(interest["word"], "agent")
        self.assertEqual(interest["finds"], ["owner/repo1"])

    def test_a_missing_score_file_is_unknown_not_zero(self):
        self.assertIsNone(self.studio.data()["score"]["latest"])

    def test_the_weekly_exam_logs_give_the_score_and_its_history(self):
        logs = os.path.join(self.root, "exam-weekly")
        write(os.path.join(logs, "exam-20261202.log"), "SCORE exam4: 6/89\nIDEAS exam4: 8/29 gating ideas (bar 21); x\n")
        write(os.path.join(logs, "exam-20261209.log"), "IDEAS exam4: 7/29 gating ideas strict(checked); shown-anywhere 7/29 (bar 21); y\n")
        write(os.path.join(logs, "exam-20261210.log"), "NOT RUN - the exam seal does not check\n")
        write(os.path.join(logs, "notes.txt"), "IDEAS exam4: 29/29 (bar 21)\n")
        score = self.module.read_score(logs)
        self.assertEqual((score["latest"], score["outOf"], score["pass_"]), (7, 29, 21))
        self.assertEqual([h["found"] for h in score["history"]], [8, 7])
        self.assertIn("2026-12-09", score["source"])

    def test_a_score_file_in_json_is_read_too(self):
        path = os.path.join(self.root, "score.json")
        write(path, json.dumps({"found": 12, "out_of": 29, "bar": 21}))
        self.assertEqual(self.module.read_score(path)["latest"], 12)
        write(path, "{not json")
        self.assertIsNone(self.module.read_score(path)["latest"])


class MarkTests(StudioCase):
    def test_progress_requires_evidence_and_binary_marks(self):
        self.radar.SETTINGS["index.radar_lists_dir"] = self.runs
        path = os.path.join(self.runs, date.today().isoformat(), "gitradar-repos-daily.txt")
        write(path, "".join(f"[REPO] sample/r{i} | stars:5\n" for i in range(200)))
        self.studio.mark("sample/other", "useful")
        self.studio.mark("sample/r1", "tried")
        result = self.studio.mark("sample/r180", "notforme")["marks"]
        self.assertEqual(result["count"], 3)
        progress = result.get("learning", {})
        self.assertEqual(progress.get("usable"), 1)
        self.assertEqual(progress["not_useful"], 1)
        self.assertFalse(progress["ready"])
        self.assertNotIn("sample", json.dumps(progress))
        self.assertEqual(self.studio.data()["realMarks"], result)
        cleared = self.studio.mark("sample/r180", None, undo_of="notforme")
        self.assertEqual(cleared["marks"]["learning"]["usable"], 0)

    def test_a_mark_goes_through_the_radars_recorder(self):
        answer = self.studio.mark("owner/repo1", "notforme")
        self.assertEqual(answer["mark"], "notforme")
        events = self.radar.read_outcomes()
        self.assertEqual([(e["finding"], e["state"], e["source"]) for e in events],
                         [("owner/repo1", "irrelevant", "studio")])
        self.assertEqual(self.studio.data()["marks"]["owner/repo1"], answer["record"])
        self.assertEqual(answer["record"]["verdict"], "irrelevant")

    def test_changing_a_mark_on_another_axis_keeps_the_verdict(self):
        # An older page sends the mark it replaces as undo. Tried does not replace a verdict.
        self.studio.mark("owner/repo1", "useful")
        answer = self.studio.mark("owner/repo1", "tried", undo_of="useful")
        self.assertEqual(answer["mark"], "tried")
        self.assertEqual((answer["record"]["verdict"], answer["record"]["tried"]), ("useful", True))
        self.assertEqual({e["state"] for e in self.radar.read_outcomes()}, {"useful", "tried"})

    def test_changing_the_verdict_takes_back_the_old_one(self):
        self.studio.mark("owner/repo1", "useful")
        self.studio.mark("owner/repo1", "notforme", undo_of="useful")
        self.assertEqual([e["state"] for e in self.radar.read_outcomes()], ["irrelevant"])

    def test_clearing_a_mark_leaves_nothing_behind(self):
        self.studio.mark("owner/repo1", "known")
        answer = self.studio.mark("owner/repo1", None, undo_of="known")
        self.assertIsNone(answer["mark"])
        self.assertEqual(self.radar.read_outcomes(), [])
        self.assertEqual(answer["marks"]["count"], 0)

    def test_withdrawing_one_of_two_records_keeps_the_other(self):
        self.radar.record_outcome("owner/repo1", "useful")
        self.radar.record_outcome("owner/repo1", "useful")
        left = self.radar.withdraw_outcome("owner/repo1", "useful")
        self.assertEqual(left["count"], 1)

    def test_a_bad_name_or_mark_is_refused_and_writes_nothing(self):
        for name, mark in (("not a repo", "useful"), ("owner/repo1", "love-it")):
            with self.assertRaises(self.module.StudioError) as caught:
                self.studio.mark(name, mark)
            self.assertEqual(caught.exception.status, 400)
        self.assertEqual(self.radar.read_outcomes(), [])


class StateTests(StudioCase):
    def test_agent_handoff_allows_saves_and_preserves_them_when_it_returns(self):
        started, release = threading.Event(), threading.Event()
        body = dict(intent="adoption_spike", target="owner/tool", file_with_agent=True)
        agent = self.module.Agent(self.studio.settings)

        def handoff(intent, payload):
            started.set()
            self.assertTrue(release.wait(10))
            return {"task": "t_123abc"}

        with patch.object(agent, "file_handoff", side_effect=handoff) as file_task:
            path = Path(self.studio.state_path)
            path.write_bytes(b"{")
            with self.assertRaises(self.module.StudioError) as caught:
                self.studio.upsert_action(body, agent)
            self.assertEqual(caught.exception.status, 500)
            self.assertEqual(path.read_bytes(), b"{")
            file_task.assert_not_called()

            path.write_bytes(b"{}")
            with ThreadPoolExecutor(max_workers=2) as pool:
                action = pool.submit(self.studio.upsert_action, body, agent)
                try:
                    self.assertTrue(started.wait(5))
                    save = pool.submit(self.studio.save_state, {"ideaOrder": ["prism"]})
                    self.assertTrue(save.result(timeout=5)["saved"])
                    self.assertNotIn("actions", self.studio.state())
                finally:
                    release.set()
                self.assertEqual(action.result()["action"]["agent_task"], "t_123abc")
            self.assertEqual(self.studio.state()["studio"], {"ideaOrder": ["prism"]})
            self.assertEqual(self.studio.state()["actions"][0]["agent_task"], "t_123abc")
            with self.assertRaises(self.module.StudioError) as conflict:
                self.studio.upsert_action(dict(body, restore=True), agent)
            self.assertEqual(conflict.exception.status, 409)
            file_task.assert_called_once()

    def test_the_arrangement_is_saved_privately_and_never_holds_marks(self):
        self.studio.save_state({"ideaOrder": ["prism", "lantern"], "marks": {"x/y": {"m": "useful"}}})
        path = os.path.join(self.root, "studio.json")
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        with open(path, encoding="utf-8") as handle:
            doc = json.load(handle)
        self.assertEqual(doc["studio"], {"ideaOrder": ["prism", "lantern"]})

    def test_saving_the_arrangement_keeps_evidence_and_checks(self):
        self.studio.save_check(self.module.check_record(SAMPLE_ANSWER, "screen selection", "prism", "2026-12-11"))
        self.studio.save_state({"ideaOrder": ["lantern", "prism"]})
        data = self.studio.data()
        prism = next(i for i in data["ideas"] if i["id"] == "prism")
        self.assertTrue(prism["checked"])
        self.assertEqual(data["check"]["idea"], "screen selection")

    def test_an_oversized_arrangement_is_refused(self):
        with self.assertRaises(self.module.StudioError) as caught:
            self.studio.save_state({"notes": "x" * (self.module.STATE_MAX_BYTES + 10)})
        self.assertEqual(caught.exception.status, 413)


SAMPLE_ANSWER = {
    "budget": {"elapsed": 21.3, "phases": {"index": 2.3, "searches": 5.7}},
    "lanes": [{"lane": "index", "state": "ok", "detail": "300 rows", "rows": 300, "searches": 0},
              {"lane": "web", "state": "off", "detail": "off in settings", "rows": 0, "searches": 0}],
    "parts": {"exists": [{"full_name": "a/one", "description": "does it \u2014 well", "link": "https://github.com/a/one",
                          "stars": 9, "detail": "last push 2026-12-01"}],
              "dead": [{"full_name": "b/old", "description": "did it once", "link": "https://github.com/b/old"}],
              "already_ours": {"repos": [{"full_name": "a/one"}, {"full_name": "c/mine"}], "notes": []},
              "gap": {"found": {"exists": 1, "dead": 1, "unchecked": 0},
                      "searched": {"index": 300, "live_searches": 4}}},
    "whos_asking": {"people": 1, "requests": 2, "window": {"start": "2025-12-11", "end": "2026-12-11"},
                    "sources": {"hacker_news": {"state": "ok", "rows": 1,
                                                "items": [{"snippet": "I want this", "link": "https://news.ycombinator.com/item?id=1"}]}}},
}


class CheckTests(StudioCase):
    def test_check_runner_forwards_opt_in_and_keeps_optional_sections(self):
        answer = dict(SAMPLE_ANSWER, decomposition={"summary": {}}, sanity={"warnings": []})
        self.studio.settings["decompose.enabled"] = True
        runner, result = self.run_check(f"import sys, json\nassert '--decompose' in sys.argv\n"
                                        f"print(json.dumps({answer!r}))\n")
        self.assertEqual(result["state"], "done", result)
        for key in ("decomposition", "sanity"):
            self.assertEqual(result["check"][key], answer[key])
        with self.assertRaises(self.module.StudioError):
            runner.start("idea", None, "false")

    def test_a_check_answer_becomes_lanes_and_evidence(self):
        record = self.module.check_record(SAMPLE_ANSWER, "screen selection", "prism", "2026-12-11")
        self.assertEqual([l["state"] for l in record["lanes"]], ["ok", "off"])
        self.assertEqual(record["lanes"][1]["consequence"], "Additional GitHub repositories may be missing.")
        rels = [(e["rel"], e["name"], e["inLibrary"]) for e in record["evidence"]]
        self.assertEqual(rels[:3], [("exists", "a/one", True), ("build", "c/mine", True), ("notes", "b/old", False)])
        self.assertEqual(rels[3][0], "asking")
        self.assertNotIn("\u2014", record["evidence"][0]["why"])

    def test_a_new_check_replaces_only_the_old_checks_rows(self):
        state = {"evidence": {"prism": [{"id": "mine", "rel": "notes", "origin": "owner"}]}}
        with open(os.path.join(self.root, "studio.json"), "w", encoding="utf-8") as handle:
            json.dump(state, handle)
        record = self.module.check_record(SAMPLE_ANSWER, "screen selection", "prism", "2026-12-11")
        self.studio.save_check(record)
        self.studio.save_check(record)
        rows = self.studio.state()["evidence"]["prism"]
        self.assertEqual(sum(1 for r in rows if r.get("origin") == "check"), len(record["evidence"]))
        self.assertEqual(rows[0]["id"], "mine")

    def run_check(self, script):
        fake = os.path.join(self.root, "fake-check.py")
        write(fake, script)
        runner = self.module.CheckRunner(self.studio, self.settings_path, command=[sys.executable, fake])
        return runner, self.run_and_wait(runner)

    def run_and_wait(self, runner):
        job = runner.start("screen selection", "prism")
        for _ in range(100):
            status = runner.status(job["id"])
            if status["state"] != "running":
                return status
            time.sleep(0.05)
        self.fail("the check never finished")

    def test_unreadable_state_fails_the_job_and_allows_retry_after_repair(self):
        path = Path(self.studio.state_path)
        path.write_bytes(b'{"studio":')
        runner, status = self.run_check(f"import json\nprint(json.dumps({SAMPLE_ANSWER!r}))\n")
        self.assertEqual(status["state"], "failed")
        self.assertEqual(status["error"], "the studio file cannot be read, so nothing was changed")
        self.assertEqual(path.read_bytes(), b'{"studio":')
        path.write_bytes(b"{}")
        self.assertEqual(self.run_and_wait(runner)["state"], "done")
        self.assertEqual(self.studio.state()["lastCheck"]["ideaId"], "prism")

    def test_the_runner_runs_the_real_command_and_saves_the_answer(self):
        runner, status = self.run_check("import json,sys\nassert sys.argv[1:3]==['idea-check','screen selection']\n"
                                        f"print(json.dumps({SAMPLE_ANSWER!r}))\n")
        self.assertEqual(status["state"], "done")
        self.assertEqual(self.studio.state()["lastCheck"]["ideaId"], "prism")

    def test_a_failed_command_is_reported_not_saved(self):
        runner, status = self.run_check("import sys\nprint('no token', file=sys.stderr)\nsys.exit(2)\n")
        self.assertEqual(status["state"], "failed")
        self.assertIn("no token", status["error"])
        self.assertNotIn("lastCheck", self.studio.state())

    def test_one_check_at_a_time(self):
        fake = os.path.join(self.root, "slow.py")
        write(fake, "import time\ntime.sleep(1)\n")
        runner = self.module.CheckRunner(self.studio, None, command=[sys.executable, fake])
        runner.start("one", None)
        with self.assertRaises(self.module.StudioError) as caught:
            runner.start("two", None)
        self.assertEqual(caught.exception.status, 409)

    def test_an_empty_idea_is_refused(self):
        runner = self.module.CheckRunner(self.studio, None)
        with self.assertRaises(self.module.StudioError):
            runner.start("   ", None)


class ServerTests(StudioCase):
    def setUp(self):
        super().setUp()
        self.server = self.module.make_server(self.studio, 0, token="tok")
        self.port = self.server.server_address[1]
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def call(self, method, path, body=None, headers=None, host=None):
        request = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", method=method,
                                         data=None if body is None else json.dumps(body).encode())
        request.add_header("Host", host or f"127.0.0.1:{self.port}")
        for key, value in (headers or {}).items():
            request.add_header(key, value)
        # The studio is on this machine; a proxy named in the environment must not be in the way.
        direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with direct.open(request, timeout=10) as answer:
                return answer.status, answer.read().decode()
        except urllib.error.HTTPError as error:
            with error:
                return error.code, error.read().decode()

    def map_request(self, suffix="", body=None, expected=200):
        headers = {"Content-Type": "application/json", "X-GitRadar-Studio": "tok", "Origin": "null"}
        status, text = self.call("GET" if body is None else "POST", "/api/map" + suffix, body, headers)
        self.assertEqual(status, expected, text[:250])
        return json.loads(text)

    def test_landscape_cache_reuses_points_but_refreshes_dreams_and_rebuilds(self):
        folder = self.seed_landscape()
        first = self.studio._map_files()
        with patch.object(self.module, "_has_surrogate", side_effect=AssertionError("rescanned cached graph")):
            self.assertIs(first["data"], self.studio._map_files()["data"])
        with patch.object(self.module.landscape, "compute_shelves", side_effect=AssertionError("eager shelves")), \
                patch.object(self.module.landscape, "top_neighbors_for", side_effect=AssertionError("full scan")):
            self.assertEqual(self.studio.data()["mapSummary"]["repoCount"], 5)
        self.module.dreaming.write_dreams(folder, dict(method="deterministic", proposals=[]))
        self.studio.dismiss_dream(dict(id="drm-one"))
        summary = self.studio.data()["mapSummary"]
        self.assertEqual(summary["dreams"]["method"], "deterministic")
        self.assertEqual(summary["dismissedDreamIds"], ["drm-one"])
        self.assertIs(first["groups"], self.studio._map_files()["groups"])
        self.seed_landscape(offset=10)
        self.assertEqual(self.map_request()["points"][0]["g"], [10])
        self.assertEqual(first["data"][0]["g"], [0])

    def test_landscape_malformed_dreams_leave_map_available(self):
        path = self.seed_landscape() / "map-dreams.json"
        proposal = dict(id="d", title="Test", pitch="Pitch", gap="Gap", provenance="deterministic",
                        region_labels=["A", "B"], building_blocks=[dict(repo="owner/repo1")])
        path.write_text(json.dumps(dict(proposals=[proposal])))
        self.assertEqual(self.map_request()["dreams"]["proposals"], [proposal])

        invalid = [5, [{}], [None], [dict(proposal, region_labels=[1])], [dict(proposal, building_blocks=[])]]
        for key in ("id", "title", "pitch", "gap", "provenance", "region_labels", "building_blocks"):
            invalid.append([dict(proposal, **{key: None})])
        for key in ("repo", "title", "desc", "role"):
            invalid.append([dict(proposal, building_blocks=[dict({"repo": "owner/repo1"}, **{key: 1})])])
        for proposals in invalid:
            with self.subTest(proposals=proposals):
                path.write_text(json.dumps(dict(proposals=proposals)))
                self.assertIsNone(self.studio.data()["mapSummary"]["dreams"])
                self.assertIsNone(self.map_request()["dreams"])

    def test_landscape_invalid_region_sims_disable_map(self):
        path = self.seed_landscape() / "map-groups.json"
        level = json.loads(path.read_bytes())[0]
        for scores in (5, None, [], {"0:1": True}, {"0:1": "bad"}, {"0:1": float("nan")}, {"0:1": float("inf")}):
            with self.subTest(scores=scores):
                path.write_text(json.dumps([dict(level, region_sims=scores)]))
                self.assertFalse(self.studio.data()["mapSummary"]["available"])
                self.map_request("/dream", {}, 404)
        del level["region_sims"]
        path.write_text(json.dumps([level]))
        self.assertTrue(self.map_request("/dream", {})["dreams"]["proposals"])

    def test_landscape_lone_surrogates_are_isolated_to_bad_artifact(self):
        folder = self.seed_landscape()
        dreams = self.studio.dream({"deterministic": True})["dreams"]
        files = {part: folder / f"map-{part}.json" for part in ("data", "groups", "meta", "dreams")}
        for part, path in files.items():
            with self.subTest(part=part):
                original = path.read_bytes()
                doc = json.loads(original)
                if part == "data":
                    doc[0]["s"] = "bad\ud800"
                elif part == "groups":
                    doc[0]["groups"][0]["words"].append("\udfff")
                elif part == "meta":
                    doc["extra"] = [{"\ud800": "nested key"}]
                else:
                    doc["proposals"][0]["building_blocks"][0]["desc"] = "\ud800"
                path.write_text(json.dumps(doc))
                try:
                    self.assertEqual(self.call("GET", "/")[0], 200)
                    status, raw = self.call("GET", "/api/data", headers={"X-GitRadar-Studio": "tok"})
                    self.assertEqual(status, 200)
                    summary = json.loads(raw)["mapSummary"]
                    self.assertEqual(summary["available"], part == "dreams")
                    if part == "dreams":
                        self.assertIsNone(summary["dreams"])
                        self.assertIsNone(self.map_request()["dreams"])
                    else:
                        self.map_request(expected=404)
                finally:
                    path.write_bytes(original)
        dreams["proposals"][0]["title"] = "\U0001f30d"
        files["dreams"].write_text(json.dumps(dreams))
        self.assertEqual(self.map_request()["dreams"]["proposals"][0]["title"], "\U0001f30d")

    def test_landscape_wrong_shapes_leave_studio_available(self):
        folder = self.seed_landscape()
        self.assertTrue(self.studio.data()["mapSummary"]["available"])
        bad_points = [dict(n=None), dict(g=[]), dict(g=[True]), dict(g=[4]), dict(x=float("inf")),
                      dict(y="bad"), dict(nb=[[0, float("nan")]]), dict(nb=[[False, .9]]),
                      dict(nb=[[9, .9]]), dict(nb=[{}])]
        points = json.loads((folder / "map-data.json").read_bytes())
        level = json.loads((folder / "map-groups.json").read_bytes())[0]
        broken = {"data": [[1, 2], [{}], *[[dict(points[0], **bad), *points[1:]] for bad in bad_points]],
                  "groups": [[], [{}], [dict(level, count=True)], [dict(level, groups=[{}])]],
                  "meta": [[], {"twins": [[1]]}, {"twin_threshold": "<b>"}]}
        for part, invalid in broken.items():
            path = folder / f"map-{part}.json"
            original = path.read_bytes()
            for value in invalid:
                with self.subTest(part=part, value=str(value)[:80]):
                    path.write_text(json.dumps(value))
                    self.assertFalse(self.studio.data()["mapSummary"]["available"])
            path.write_text("[{}]" if part != "meta" else "[]")
            self.assertEqual(self.call("GET", "/")[0], 200)
            status, payload = self.call("GET", "/api/data", headers={"X-GitRadar-Studio": "tok"})
            self.assertEqual(status, 200)
            self.assertFalse(json.loads(payload)["mapSummary"]["available"])
            self.map_request(expected=404)
            path.write_text("{")
            self.assertFalse(self.studio.data()["mapSummary"]["available"])
            path.write_bytes(original)
        self.assertTrue(self.studio.data()["mapSummary"]["available"])

    def test_landscape_members_retain_all_eight_names_after_center_shifts(self):
        folder = self.seed_landscape()
        points, groups, saved = [], [], []
        for i in range(8):
            names = [f"group{i}/item{k}" for k in range(50)]
            points.extend(dict(n=name, g=[i], nb=[], x=.2, y=.3) for name in names)
            groups.append(dict(id=i, words=[], medoid=names[25], anchors=names[25:]))
            saved.append(dict(level_count=8, name=f"Region {i}", medoid_repo=names[0], anchor_repos=names[:25]))
        (folder / "map-data.json").write_text(json.dumps(points))
        path = folder / "map-groups.json"
        path.write_text(json.dumps([dict(count=8, groups=groups)]))
        before = path.read_bytes()
        for record in saved:
            response = self.studio.save_region(record)
        for levels in (response["levels"], self.map_request()["levels"]):
            self.assertEqual([g.get("custom_name") for g in levels[0]["groups"]], [r["name"] for r in saved])
            self.assertFalse(any("members" in g for g in levels[0]["groups"]))
        self.assertEqual(path.read_bytes(), before)

    def test_landscape_neighbors_are_small_live_and_guarded(self):
        url = "/api/map/neighbors?target=owner%2Frepo1"
        self.assertEqual(self.call("GET", url)[0], 403)
        self.assertEqual(self.call("GET", url, host="other.example")[0], 421)
        self.assertEqual(self.map_request("/neighbors?target=unknown/tool")["neighbors"], [])
        self.seed_landscape()
        from contextlib import closing
        from gitradar_signals_core import open_writer
        result = self.map_request("/neighbors?target=owner%2Frepo1")
        self.assertEqual(result["target"], "owner/repo1")
        with patch.object(self.module.dreaming, "read_dreams", side_effect=AssertionError("unrelated file")):
            self.assertEqual(self.studio.map_neighbors("owner/repo1"), result)
        self.assertEqual(len(result["neighbors"]), 3)
        self.assertTrue(all(set(row) == {"name", "sim"} for row in result["neighbors"]))
        with closing(open_writer(Path(self.data) / "repo-signals.sqlite")) as db:
            db.execute("INSERT INTO repo_signals(repo_norm, lineage_kind) VALUES ('owner/repo2','suspected_impersonator')")
            db.commit()
        filtered = self.map_request("/neighbors?target=owner/repo1")["neighbors"]
        self.assertEqual([r["name"] for r in filtered], ["old/one", "new/find", "outside/extra"])
        self.assertEqual(filtered, self.studio.data()["mapSummary"]["neighbors"]["owner/repo1"])
        self.assertEqual(self.map_request("/neighbors?target=unknown/tool")["neighbors"], [])

    def test_landscape_region_level_range(self):
        body = dict(anchor_repos=["owner/repo1"], name="Ideas")
        for count in (2, 3, 6, 8, 127, 256):
            result = self.map_request("/regions", dict(body, level_count=count))
            self.assertEqual(result["region"]["level_count"], count)
        for count in (1, 257, True, 8.0):
            self.map_request("/regions", dict(body, level_count=count), 400)

    def test_landscape_dismiss_restore_agreement(self):
        url = "/dream/dismiss"
        self.map_request(url, dict(id="a", restore=False))
        self.assertEqual(self.studio.state()["dismissed_dreams"], ["a"])
        self.assertEqual(self.map_request(url, dict(id="a", restore=True))["dismissedDreamIds"], [])
        self.map_request(url, dict(id="a", restore=False, dismissed=True))
        self.map_request(url, dict(id="a", restore=True, dismissed=False))
        for bad in (dict(restore=True, dismissed=True), dict(restore=False, dismissed=False),
                    dict(restore=1), dict(restore=None), dict(restore="yes")):
            self.map_request(url, dict(id="a", **bad), 400)

    def test_landscape_dream_prior_pairs_from_both_evidence_sources(self):
        folder = self.seed_landscape()
        path = folder / "map-data.json"
        points = json.loads(path.read_bytes())
        points[3].update(n="zzz/find", src=["library"])
        path.write_text(json.dumps(points))
        for key in ("evidence", "added"):
            rows = [dict(kind="repo", name=f"owner/repo{i}", note="private text") for i in (1, 2)]
            state = {"evidence": {"prism": rows}} if key == "evidence" else {"studio": {"ideas": {"prism": {"added": rows}}}}
            self.studio._write_state(state)
            engine = self.module.dreaming
            with patch.object(engine, "generate_dream_proposals", wraps=engine.generate_dream_proposals) as generate:
                proposal = self.studio.dream({"deterministic": True})["dreams"]["proposals"][0]
            self.assertNotIn("private text", json.dumps(generate.call_args.kwargs["existing_ideas"]))
            self.assertEqual({b["repo"] for b in proposal["building_blocks"]}, {"owner/repo1", "zzz/find"})

    def test_landscape_public_overlays_and_bounded_summary(self):
        from test_display import seed_display
        import sqlite3
        from contextlib import closing

        self.assertFalse(self.studio.data()["mapSummary"]["available"])
        self.assertIn("not been built", self.map_request(expected=404)["error"])
        self.map_request("/dream", {}, 404)
        self.seed_landscape()
        seed_display(Path(self.data))
        db_path = os.path.join(self.root, "index.db")
        self.studio.settings["index.db_path"] = db_path
        with closing(sqlite3.connect(db_path)) as db:
            db.execute("CREATE TABLE repos(full_name TEXT, stars INTEGER, language TEXT, note TEXT)")
            db.execute("INSERT INTO repos VALUES ('owner/repo1', 42, 'Python', 'private marker')")
            db.commit()
        summary = self.studio.data()["mapSummary"]
        self.assertEqual(summary["repoCount"], 5)
        self.assertEqual(len(summary["neighbors"]["owner/repo1"]), 3)
        self.assertIn("old/one", summary["neighbors"])
        self.assertEqual(summary["shelves"], {"near_twins": [], "beside_useful": []})
        self.assertLess(len(json.dumps(summary)), 100000)
        self.assertNotIn("points", summary)
        summary["neighbors"] = {f"owner/r{i}": summary["neighbors"]["owner/repo1"] for i in range(5000)}
        self.assertLess(len(json.dumps(self.module._bounded_map_summary(summary))), 100000)
        doc = self.map_request()
        point = doc["points"][0]
        self.assertEqual([point[k] for k in ("stars", "lang", "cls", "vit", "inst", "libSlug", "canonical")],
                         [42, "Python", "ADOPT", "active", "installed", "owner-repo1", "owner/repo1"])
        self.assertNotIn("private marker", json.dumps(doc))
        for key in ("note", "verdict_meta", "local_installs", "roots", "deferral"):
            self.assertNotIn(key, point)
        private = dict(note="private", notes="private", verdict_meta={}, reason_code="private", roots=[],
                       deferral={"reason": "private"}, local_installs=[], data_dir="private", db_path="private")
        private["deferral.reason"] = "private"
        self.assertEqual(self.module.without_notes({"map": [private]}), {"map": [{"deferral": {}}]})

    def test_landscape_region_crud_reset_rebuild_and_validation(self):
        folder = self.seed_landscape()
        body = dict(level_count=2, anchor_repos=["owner/repo1", "old/one"], medoid_repo="owner/repo1", name="Measurements")
        for bad in [dict(name=x) for x in ("", "<script>", "a\u200bb", "a\nb", "x" * 81)] + [
                dict(level_count=True), dict(level_count=257), dict(anchor_repos=[]), dict(anchor_repos=["bad"]),
                dict(medoid_repo="bad"), dict(auto_words=[{}]), dict(auto_words=["x"] * 9), dict(group_id=False)]:
            self.map_request("/regions", dict(body, **bad), 400)
        record = self.map_request("/regions", body)["region"]
        self.assertTrue(record["id"].startswith("mrn_"))
        updated = self.map_request("/regions", dict(body, anchor_repos=body["anchor_repos"][::-1], name="Inputs"))
        self.assertEqual(updated["region"]["id"], record["id"])
        self.assertEqual(len(updated["regionNames"]), 1)
        self.studio.save_state({})
        self.seed_landscape(offset=4)
        self.assertEqual(self.map_request()["levels"][0]["groups"][0]["custom_name"], "Inputs")
        self.assertNotIn("Inputs", (folder / "map-groups.json").read_text())
        delete = dict(id=record["id"], delete=True)
        self.assertFalse(self.map_request("/regions", delete)["regionNames"])
        self.map_request("/regions", delete, 404)
        self.assertEqual(self.map_request("/regions", dict(record, restore=True))["region"]["id"], record["id"])

    def test_landscape_dream_generation_and_dismissal(self):
        folder = self.seed_landscape()
        for bad in ({"count": True}, {"count": 9}, {"count": 0}, {"deterministic": 1}):
            self.map_request("/dream", bad, 400)
        for enabled in (False, True):
            self.studio.settings["dreaming.enabled"] = enabled
            self.studio.settings["dreaming.endpoint"] = "invalid"
            doc = self.map_request("/dream", dict(count=1, deterministic=not enabled))["dreams"]
            self.assertEqual(doc["method"], "deterministic")
            self.assertEqual(doc, json.loads((folder / "map-dreams.json").read_bytes()))
        ident = doc["proposals"][0]["id"]
        for bad in (dict(id="!"), dict(id={}), dict(id=ident, dismissed=1)):
            self.map_request("/dream/dismiss", bad, 400)
        for _ in range(2):
            self.assertEqual(self.map_request("/dream/dismiss", dict(id=ident))["dismissedDreamIds"], [ident])
        self.studio.save_state({})
        self.assertEqual(self.studio.state()["dismissed_dreams"], [ident])
        self.assertFalse(self.map_request("/dream", dict(deterministic=True))["dreams"]["proposals"])
        self.assertEqual(self.map_request("/dream/dismiss", dict(id=ident, dismissed=False))["dismissedDreamIds"], [])

    def test_landscape_state_corruption_fails_closed(self):
        for field, rows in (("map_region_names", [{}]), ("dismissed_dreams", [{"id": "old"}]),
                            ("dismissed_dreams", ["id"] * 501)):
            raw = json.dumps({field: rows})
            Path(self.studio.state_path).write_text(raw)
            self.assertLessEqual(len(self.studio.state()[field]), 500)
            with self.assertRaises(self.module.StudioError):
                self.studio.save_state({})
            self.assertEqual(Path(self.studio.state_path).read_text(), raw)

    def test_inventory_refresh_is_guarded_and_gets_only_read_the_snapshot(self):
        path = "/api/local-installs/refresh"
        headers = {"Content-Type": "application/json", "X-GitRadar-Studio": "tok"}
        root = os.path.join(self.root, "private-root")
        write(os.path.join(root, "repo1", ".git", "config"),
              '[remote "origin"]\nurl = https://github.com/owner/repo1.git\n')
        self.radar.SETTINGS["local_installs.roots"] = [{"path": root, "kind": "installed"}]
        self.radar.SETTINGS["local_installs.max_depth"] = 2
        with patch.object(self.module, "scan_local_installs", wraps=self.module.scan_local_installs) as scan:
            self.assertEqual(self.call("POST", path, {})[0], 403)
            self.assertEqual(self.call("POST", path, {}, headers, "other.example")[0], 421)
            self.assertEqual(self.call("POST", path, {}, {"X-GitRadar-Studio": "tok"})[0], 415)
            self.assertEqual(self.call("POST", path, [], headers)[0], 400)
            scan.assert_not_called()
            status, text = self.call("POST", path, {}, headers)
            self.assertEqual(status, 200, text)
            self.assertNotIn("private-root", text)
            self.assertEqual(json.loads(text)["repos"]["owner/repo1"]["status"], "installed")
            for url in ("/", "/api/data", "/api/library?q=repo1"):
                status, text = self.call("GET", url, headers=headers)
                self.assertEqual(status, 200)
                self.assertNotIn("private-root", text)
                self.assertIn("install_status", text)
            self.assertEqual(json.loads(text)["pages"][0]["install_status"], "installed")
            scan.assert_called_once_with(self.radar.SETTINGS["local_installs.roots"], max_depth=2,
                                         external_manifest_path=None)
        with patch.object(self.module, "write_installs_cache", side_effect=OSError(root)):
            status, text = self.call("POST", path, {}, headers)
            self.assertEqual(status, 500)
            self.assertNotIn("private-root", text)

    def test_the_page_is_served_with_the_live_data_inline(self):
        status, page = self.call("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("window.GR_DATA=", page)
        self.assertIn("owner/repo1", page)
        self.assertIn('window.GR_API={"token":"tok"}', page)
        self.assertNotIn("/*JS*/", page)

    def test_another_host_name_is_refused(self):
        status, _ = self.call("GET", "/", host="attacker.example")
        self.assertEqual(status, 421)

    def test_a_write_without_the_token_is_refused(self):
        status, _ = self.call("POST", "/api/mark", {"name": "owner/repo1", "mark": "useful"},
                              {"Content-Type": "application/json"})
        self.assertEqual(status, 403)
        self.assertEqual(self.radar.read_outcomes(), [])

    def test_a_write_that_is_not_json_is_refused(self):
        status, _ = self.call("POST", "/api/mark", {"name": "owner/repo1", "mark": "useful"},
                              {"Content-Type": "text/plain", "X-GitRadar-Studio": "tok"})
        self.assertEqual(status, 415)

    def post_record(self, path, body, expected=200):
        headers = {"Content-Type": "application/json", "X-GitRadar-Studio": "tok"}
        status, text = self.call("POST", "/api/" + path, body, headers)
        self.assertEqual(status, expected, text)
        return json.loads(text)

    def test_defer_seeds_only_omitted_baselines_and_refuses_bad_input(self):
        name = "owner/repo1"
        with patch.object(self.module, "DisplayData") as display:
            display.return_value.fields.return_value = {"signal_pushed_at": "2026-01-02", "activity_changed_at": "2026-01-01"}
            result = self.post_record("mark", {"name": name, "deferral": {"baseline_activity_changed_at": None}})
            watch = result["record"]["deferral"]
            self.assertEqual(watch["baseline_pushed_at"], "2026-01-02")
            self.assertIsNone(watch["baseline_activity_changed_at"])
        for bad in ([], {"until": "bad"}, {"on_activity": "none"}, {"created_at": "bad"}, {"reason": []}):
            self.post_record("mark", {"name": name, "deferral": bad}, 400)
        self.post_record("mark", {"name": name, "note": "oops", "deferral": None}, 400)
        self.assertEqual(self.studio.marks()[name]["deferral"], watch)
        self.assertIsNone(self.post_record("mark", {"name": name, "deferral": None})["record"]["deferral"])

    def test_actions_are_durable_and_only_saved_after_successful_filing(self):
        body = dict(intent="adoption_spike", target="Org/Tool", note="private", file_with_agent=True)
        agent = self.server.RequestHandlerClass.agent
        with patch.object(agent, "file_handoff", side_effect=self.module.StudioError(503, "offline")):
            self.post_record("actions", body, 503)
        self.assertNotIn("actions", self.studio.state())
        with patch.object(agent, "file_handoff", return_value={"task": "t_aabbcc"}) as file_task:
            action = self.post_record("actions", body)["action"]
            self.assertNotIn("private", str(file_task.call_args))
        self.assertEqual(action["agent_task"], "t_aabbcc")
        saved = self.post_record("actions", dict(body, target="org/tool", file_with_agent=False))
        self.assertEqual(len(saved["actions"]), 1)
        for field in ("id", "created_at", "agent_task"):
            self.assertEqual(saved["action"][field], action[field])
        self.studio.save_state({})
        self.assertEqual(self.studio.data()["actions"], saved["actions"])
        ident = action["id"]
        for status in ("done", "open"):
            changed = self.post_record("actions/update", dict(id=ident, status=status))
            self.assertEqual(changed["actions"][0]["status"], status)
        self.assertFalse(self.post_record("actions/update", dict(id=ident, delete=True))["actions"])
        self.post_record("actions/update", dict(id=ident, delete=True), 404)
        self.assertEqual(self.post_record("actions", action)["action"]["id"], ident)
        for bad in (dict(intent="unknown"), dict(target="../tool"), dict(peers=["tool"] * 5), dict(url="file:bad"),
                    dict(status="pending"), dict(file_with_agent=1), dict(pinned_sha="abc"), dict(idea_id="a" * 81)):
            self.post_record("actions", dict(body, **bad), 400)

    def test_handoff_sanitises_prompt_and_build_endpoint_keeps_existing_contract(self):
        agent = self.server.RequestHandlerClass.agent
        payload = {"target": "org/tool", "peers": ["org/peer"], "note": "do not share",
                   "context": [{"path": "hidden", "text": os.path.join(tempfile.gettempdir(), "private-fixture")}]}
        with patch.object(agent, "ask", return_value={"answer": "Filed t_abcdef."}) as ask:
            for intent, title in (("send_to_review_queue", "Deep review: org/tool"), ("adoption_spike", "Spike: org/tool"),
                                  ("compare_against_existing", "Compare: org/tool vs org/peer"), ("build", "Build: Plan")):
                result = self.post_record("handoff", dict(intent=intent, payload=dict(payload, title="Plan")))
                self.assertEqual(result, {"task": "t_abcdef"})
                self.assertIn(title, ask.call_args.args[0])
                for secret in ("do not share", "private-fixture", "hidden"):
                    self.assertNotIn(secret, str(ask.call_args))
            ask.return_value = {"answer": "no task"}
            self.post_record("handoff", dict(intent="adoption_spike", payload=payload), 502)
            self.post_record("handoff", dict(intent="invalid", payload=payload), 400)
        idea = self.studio.data()["ideas"][0]
        with patch.object(agent, "file_build", return_value="t_ccbbaa") as build:
            self.assertEqual(self.post_record("build", dict(ideaId=idea["id"], steps=["Try"])), {"task": "t_ccbbaa"})
            self.assertEqual(build.call_args.args[1], ["Try"])

    def test_comparisons_match_by_direction_and_members_and_survive_reset(self):
        body = dict(repos=["Org/Tool", "page:outside", "local-slug"], relation="supersedes",
                    subject="org/tool", target="page:outside", rationale="  Works offline  ")
        for bad in (dict(repos=["a", "A"]), dict(repos=["a", ".."]), dict(subject=None), dict(target="other"),
                    dict(target="ORG/TOOL"), dict(rationale=" "), dict(relation="competes_with", winner="elsewhere")):
            self.post_record("comparisons", dict(body, **bad), 400)
        saved = self.post_record("comparisons", body)["comparison"]
        self.assertEqual((saved["rationale"], saved["provenance"]), ("Works offline", "human_curated"))
        edited = self.post_record("comparisons", dict(body, repos=body["repos"][::-1], rationale="New"))
        self.assertEqual(len(edited["comparisons"]), 1)
        self.assertEqual(edited["comparison"]["id"], saved["id"])
        changed = self.post_record("comparisons", dict(saved, relation="competes_with", winner="local-slug"))
        self.assertNotIn("subject", changed["comparison"])
        self.studio.save_state({})
        self.assertEqual(self.studio.data()["comparisons"], changed["comparisons"])
        self.assertFalse(self.post_record("comparisons/delete", saved)["comparisons"])
        self.post_record("comparisons/delete", saved, 404)

    def test_rename_and_page_keys_deduplicate_without_rewriting_members(self):
        write(os.path.join(self.library, "friendly.md"), "---\nupstream_url: https://github.com/new/tool\n---\n")
        with patch.object(self.module, "DisplayData") as display:
            display.return_value.signals = {
                "old/tool": dict(lineage_kind="renamed_or_transferred", canonical_repo="mid/tool"),
                "mid/tool": dict(lineage_kind="renamed_or_transferred", canonical_repo="new/tool")}
            action = dict(intent="adoption_spike", target="old/tool")
            original = self.post_record("actions", action)["action"]
            saved = self.post_record("actions", dict(action, target="page:friendly"))
            self.assertEqual([a["id"] for a in saved["actions"]], [original["id"]])
            self.post_record("actions", dict(action, peers=["new/tool"]), 400)
            self.post_record("actions", dict(action, peers=["page:outside", "outside"]), 400)
            body = dict(relation="supersedes", repos=["old/tool", "other"], subject="old/tool",
                        target="other", rationale="First")
            first = self.post_record("comparisons", body)["comparison"]
            for target in ("New/Tool", "page:friendly", "friendly"):
                edited = dict(body, repos=[target, "page:other"], subject=target, target="page:other")
                saved = self.post_record("comparisons", edited)
                self.assertEqual([c["id"] for c in saved["comparisons"]], [first["id"]])
                self.assertEqual(saved["comparison"]["repos"], edited["repos"])
            for pair in (["old/tool", "new/tool"], ["page:outside", "outside"], ["friendly", "old/tool"]):
                self.post_record("comparisons", dict(repos=pair, relation="complements", rationale="why"), 400)

    def test_edit_collisions_restore_conflicts_and_reopening_an_action(self):
        first = dict(repos=["a", "b"], relation="complements", rationale="first")
        a = self.post_record("comparisons", first)["comparison"]
        b = self.post_record("comparisons", dict(first, repos=["a", "c"]))["comparison"]
        edit = dict(first, id=b["id"], rationale="second")
        before = Path(self.studio.state_path).read_bytes()
        self.post_record("comparisons", edit, 409)
        self.post_record("comparisons", dict(edit, overwrite="yes"), 400)
        self.assertEqual(Path(self.studio.state_path).read_bytes(), before)
        changed = self.post_record("comparisons", dict(edit, overwrite=True))
        self.assertEqual([c["id"] for c in changed["comparisons"]], [b["id"]])
        self.post_record("comparisons", dict(a, restore=True), 409)
        self.assertEqual(self.studio.state()["comparisons"][0]["rationale"], "second")
        self.post_record("comparisons/delete", b)
        restored = self.post_record("comparisons", dict(a, restore=True))["comparison"]
        self.assertEqual(restored["created_at"], a["created_at"])
        self.post_record("comparisons", dict(a, restore=True, repos=["c", "d"]), 409)

        body = dict(intent="send_to_review_queue", target="owner/tool", note="first")
        old = self.post_record("actions", body)["action"]
        self.post_record("actions/update", dict(id=old["id"], status="done"))
        newer = self.post_record("actions", dict(body, note="second"))["action"]
        self.post_record("actions/update", dict(id=old["id"], status="open"), 409)
        self.post_record("actions/update", dict(id=old["id"], delete=True))
        self.post_record("actions", dict(old, restore=True), 409)
        self.assertEqual(self.studio.state()["actions"], [newer])
        self.post_record("actions/update", dict(id=newer["id"], delete=True))
        self.assertEqual(self.post_record("actions", dict(old, restore=True))["action"]["created_at"], old["created_at"])
        self.post_record("actions", dict(body, created_at="invalid"), 400)
        self.post_record("comparisons", dict(first, restore="yes"), 400)

    def test_deleted_comparison_id_cannot_silently_replace_a_new_rationale(self):
        body = dict(repos=["a", "b"], relation="complements", rationale="original")
        removed = self.post_record("comparisons", body)["comparison"]
        self.post_record("comparisons/delete", removed)
        current = self.post_record("comparisons", dict(body, rationale="keep me"))["comparison"]
        edit = dict(body, id=removed["id"], rationale="stale edit")
        before = Path(self.studio.state_path).read_bytes()
        self.post_record("comparisons", edit, 409)
        self.assertEqual(Path(self.studio.state_path).read_bytes(), before)
        self.assertEqual(self.studio.state()["comparisons"], [current])

        result = self.post_record("comparisons", dict(edit, overwrite=True))
        self.assertEqual(result["comparisons"], [result["comparison"]])
        self.assertEqual(result["comparison"]["id"], current["id"])
        self.assertEqual(result["comparison"]["rationale"], "stale edit")

    def test_action_edit_needs_explicit_overwrite_on_collision(self):
        body = dict(intent="adoption_spike", target="owner/one", note="first")
        a = self.post_record("actions", body)["action"]
        b = self.post_record("actions", dict(body, target="owner/two"))["action"]
        edit = dict(body, id=b["id"], note="second")
        self.post_record("actions", edit, 409)
        self.post_record("actions", dict(edit, overwrite="yes"), 400)
        self.assertEqual(self.studio.state()["actions"], [b, a])
        result = self.post_record("actions", dict(edit, overwrite=True))
        self.assertEqual(result["actions"], [result["action"]])
        self.assertEqual(result["action"]["id"], b["id"])
        self.assertEqual(result["action"]["note"], "second")

    def test_credentialed_urls_never_reach_agent(self):
        with patch.object(self.server.RequestHandlerClass.agent, "file_handoff") as handoff:
            result = self.post_record("actions", dict(intent="adoption_spike", target="a/b", file_with_agent=True,
                                                     url="https://example:fixture@example.org/item"), 400)
            self.assertIn("credentials", result["error"])
            handoff.assert_not_called()

    def test_corrupt_state_is_readable_but_all_writes_fail_closed(self):
        path = Path(self.studio.state_path)
        studio = self.studio
        before = set(os.listdir(self.ideas))
        for raw in ("{", "[]", '{"actions":null}', '{"comparisons":{}}',
                    '{"actions":[null,{}],"comparisons":[{"repos":[1]}]}'):
            path.write_text(raw)
            self.assertEqual(self.call("GET", "/")[0], 200)
            self.assertFalse(studio.data()["actions"])
            self.assertFalse(studio.data()["comparisons"])
            for operation, args in (
                (studio.save_state, ({},)), (studio.save_check, ({},)),
                (studio.create_idea, ("Fresh idea", "", "")), (studio.remove_idea, ("unknown",)),
                (studio.upsert_action, (dict(intent="adoption_spike", target="a/b"),)),
                (studio.update_action, (dict(id="missing", delete=True),)),
                (studio.upsert_comparison, (dict(repos=["a", "b"], relation="complements", rationale="pair"),)),
                (studio.delete_comparison, (dict(id="missing"),))):
                with self.subTest(raw=raw, operation=operation.__name__):
                    with self.assertRaises(self.module.StudioError) as caught:
                        operation(*args)
                    self.assertEqual(caught.exception.status, 500)
                    self.assertEqual(path.read_text(), raw)
            self.assertEqual(set(os.listdir(self.ideas)), before)

    def test_legacy_explanations_and_saved_repo_by_upstream_url(self):
        self.assertTrue(self.studio.data()["finds"]["2026-12-09"][0]["why_enriched"])
        listing = os.path.join(self.root, "example.txt")
        write(listing, "[REPO] owner/tool | score:85\n  Why it matters: fit (score 85.00, PLUGIN/SKILL)\n")
        self.assertFalse(self.module.parse_repo_list(listing)[1][0]["why_enriched"])
        write(os.path.join(self.library, "friendly.md"), '---\ntitle: Friendly\nupstream_url: "https://github.com/Far/Tool"\n---\n')
        write(os.path.join(self.library, "far-tool.md"), "---\ntitle: Different\n---\n")
        self.studio.upsert_comparison(dict(repos=["far/tool", "owner/repo1"], relation="complements", rationale="Pair"))
        with patch.object(self.module, "LIBRARY_LOADED", 0):
            self.assertIn("friendly", [p["slug"] for p in self.studio.data()["library"]])

    def test_saved_pages_remain_available_beyond_the_library_window(self):
        write(os.path.join(self.library, "outside.md"), "---\ntitle: Outside\n---\nPage\n")
        self.studio.upsert_comparison(dict(repos=["page:outside", "owner/repo1"], relation="complements", rationale="Pair"))
        with patch.object(self.module, "LIBRARY_LOADED", 0):
            self.assertIn("outside", [p["slug"] for p in self.studio.data()["library"]])

    def test_page_exposes_prose_origin_and_research(self):
        write(os.path.join(self.library, "p.md"), "---\nsummary_source: metadata\n---\n## Research \u2014 today\n")
        page = self.module.parse_page(self.library, "p.md")
        self.assertEqual((page["summary_source"], page["has_research"]), ("metadata", True))

    def test_sanity_refuses_damaged_outcomes(self):
        Path(self.radar.OUTCOMES_FILE).write_text('{"events":')
        status, body = self.call("GET", "/api/sanity?target=owner/repo1", headers={"X-GitRadar-Studio": "tok"})
        self.assertEqual(status, 500)
        self.assertIn("marks file can't be read", body)

    def test_sanity_and_deferral_private_fields_stay_out_of_agent_context(self):
        report = {"exact_match": {"reason_code": "secret", "verdict_meta": {"head_sha": "secret"}}}
        payload = {"sanity": report, "verdictMeta": {"owner/repo1": "secret"},
                   "deferral": {"reason": "secret", "until": "2026-01-01"}, "decomposition": {"reason": "kept"}}
        self.assertEqual(self.module.without_notes(payload),
                         {"sanity": {"exact_match": {}}, "deferral": {"until": "2026-01-01"},
                          "decomposition": {"reason": "kept"}})

    def test_subject_metadata_and_private_sanity(self):
        from contextlib import closing
        import gitradar_signals_core as core
        with closing(core.open_writer(self.radar.SIGNALS_DB_FILE)) as db, db:
            core.upsert_family(db, "owner/repo1", "overview",
                               dict(head_sha="abc1234", pushed_at="2026-01-01T00:00:00Z"))
        key = "owner/repo1::tools/a"
        headers = {"Content-Type": "application/json", "X-GitRadar-Studio": "tok"}
        body = dict(name=key, verdict="notforme", reason_code="duplicate")
        self.assertEqual(self.call("POST", "/api/mark", body, headers)[0], 200)
        meta = self.radar.load_outcomes()["verdict_meta"][key]
        self.assertEqual((meta["head_sha"], meta["reason_code"]), ("abc1234", "duplicate"))
        self.assertNotIn("verdict_meta", self.module.without_notes({"verdict_meta": meta}))
        url = "/api/sanity?target="
        self.assertEqual(self.call("GET", url + key)[0], 403)
        for target in ("", "x" * 301):
            self.assertEqual(self.call("GET", url + target, headers=headers)[0], 400)
        status, result = self.call("GET", url + key, headers=headers)
        self.assertEqual((status, json.loads(result)["state"]), (200, "rejected"))

    def test_a_mark_through_the_server(self):
        status, body = self.call("POST", "/api/mark", {"name": "owner/repo1", "mark": "useful"},
                                 {"Content-Type": "application/json", "X-GitRadar-Studio": "tok"})
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(body)["marks"]["count"], 1)

    def test_the_arrangement_through_the_server(self):
        status, _ = self.call("PUT", "/api/state", {"tourDone": True},
                              {"Content-Type": "application/json", "X-GitRadar-Studio": "tok"})
        self.assertEqual(status, 200)
        status, body = self.call("GET", "/api/state", headers={"X-GitRadar-Studio": "tok"})
        self.assertEqual(json.loads(body)["studio"], {"tourDone": True})

    def test_reads_of_private_data_need_the_token_too(self):
        status, _ = self.call("GET", "/api/data")
        self.assertEqual(status, 403)


class SandboxedPageTests(StudioCase):
    """Hermes Desktop shows the studio in a sandboxed frame: an opaque origin, whose calls arrive with
    `Origin: null`. Only the /api/ answers are opened to it; the page, which carries the token, never is."""

    def setUp(self):
        super().setUp()
        self.server = self.module.make_server(self.studio, 0, token="tok")
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def ask(self, method, path, headers=None, host=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            connection.request(method, path, headers={"Host": host or f"127.0.0.1:{self.port}", **(headers or {})})
            answer = connection.getresponse()
            answer.read()
            return answer.status, {k.lower(): v for k, v in answer.getheaders()}
        finally:
            connection.close()

    def test_map_sandbox_and_token(self):
        self.seed_landscape()
        for path in ("/api/map", "/api/map/neighbors", "/api/map/regions", "/api/map/dream", "/api/map/dream/dismiss"):
            method = "GET" if path in ("/api/map", "/api/map/neighbors") else "POST"
            self.assertEqual(self.ask(method, path, {"Origin": "null"})[0], 403)
            status, headers = self.ask("OPTIONS", path, {"Origin": "null", "Access-Control-Request-Method": method})
            self.assertEqual((status, headers["access-control-allow-origin"]), (204, "null"))
        status, headers = self.ask("GET", "/api/map/neighbors?target=old/one", {"Origin": "null", "X-GitRadar-Studio": "tok"})
        self.assertEqual((status, headers["access-control-allow-origin"]), (200, "null"))
        status, headers = self.ask("GET", "/api/map", {"Origin": "null", "X-GitRadar-Studio": "tok"})
        self.assertEqual((status, headers["access-control-allow-origin"]), (200, "null"))

    def test_the_pre_flight_for_an_api_call_is_answered(self):
        status, headers = self.ask("OPTIONS", "/api/mark", {"Origin": "null", "Access-Control-Request-Method": "POST"})
        self.assertEqual(status, 204)
        self.assertEqual(headers["access-control-allow-origin"], "null")
        self.assertIn("X-GitRadar-Studio", headers["access-control-allow-headers"])

    def test_an_api_answer_is_readable_by_the_sandboxed_page(self):
        status, headers = self.ask("GET", "/api/marks", {"Origin": "null", "X-GitRadar-Studio": "tok"})
        self.assertEqual(status, 200)
        self.assertEqual(headers["access-control-allow-origin"], "null")

    def test_the_page_that_carries_the_token_is_never_opened(self):
        status, headers = self.ask("GET", "/", {"Origin": "null"})
        self.assertEqual(status, 200)
        self.assertNotIn("access-control-allow-origin", headers)
        status, _ = self.ask("OPTIONS", "/", {"Origin": "null"})
        self.assertEqual(status, 404)

    def test_a_private_read_still_needs_the_token(self):
        status, _ = self.ask("GET", "/api/marks", {"Origin": "null"})
        self.assertEqual(status, 403)

    def test_no_other_origin_is_opened(self):
        for origin in ("https://example.com", "http://127.0.0.1:9999"):
            with self.subTest(origin=origin):
                _, headers = self.ask("GET", "/api/health", {"Origin": origin})
                self.assertNotIn("access-control-allow-origin", headers)
                status, _ = self.ask("OPTIONS", "/api/mark", {"Origin": origin})
                self.assertEqual(status, 404)

    def test_a_pre_flight_for_another_host_name_is_refused(self):
        status, _ = self.ask("OPTIONS", "/api/mark", {"Origin": "null"}, host="attacker.example")
        self.assertEqual(status, 421)


class MarkdownTests(unittest.TestCase):
    def setUp(self):
        self.module = load_module("studio_md", STUDIO, argv=[STUDIO], testcase=self)

    def test_text_is_escaped_before_it_is_shaped(self):
        html = self.module.markdown_to_html("A <script>x</script> and **bold** [link](https://a.example)")
        self.assertIn("&lt;script&gt;", html)
        self.assertIn("<strong>bold</strong>", html)
        self.assertIn('href="https://a.example"', html)

    def test_only_web_links_become_links(self):
        self.assertNotIn("href", self.module.markdown_to_html("[x](javascript:alert(1))"))


class SettingsEditTests(StudioCase):
    def setUp(self):
        super().setUp()
        self.radar_file = os.path.join(self.root, "radar-settings.json")
        with open(ROOT / "config" / "settings.example.json", encoding="utf-8") as handle:
            radar_doc = json.load(handle)
        radar_doc.pop("studio", None)
        radar_doc["scoring"]["relevance_words"] = {"high": ["agent"], "generic": ["cli"]}
        radar_doc.setdefault("lanes", {}).setdefault("match", {})["enabled"] = True
        radar_doc["lanes"].pop("small_new", None)  # an older radar file: this key is not in it
        with open(self.radar_file, "w", encoding="utf-8") as handle:
            json.dump(radar_doc, handle)
        self.studio.settings["studio.radar_settings_path"] = self.radar_file

    def radar_doc(self):
        with open(self.radar_file, encoding="utf-8") as handle:
            return json.load(handle)

    def test_interests_are_written_to_the_radars_file_with_a_backup(self):
        self.studio.edit_settings([{"key": "scoring.relevance_words.high", "value": ["agent", "wayland"]}])
        self.assertEqual(self.radar_doc()["scoring"]["relevance_words"]["high"], ["agent", "wayland"])
        backups = [f for f in os.listdir(self.root) if f.startswith("radar-settings.json.studio-bak-")]
        self.assertEqual(len(backups), 1)
        words = [i["word"] for i in self.studio.data()["interests"]]
        self.assertIn("wayland", words)

    def test_only_the_last_ten_backups_are_kept(self):
        for n in range(13):
            self.studio.edit_settings([{"key": "lanes.match.enabled", "value": n % 2 == 0}])
        backups = [f for f in os.listdir(self.root) if f.startswith("radar-settings.json.studio-bak-")]
        self.assertEqual(len(backups), 10)

    def test_a_key_the_radars_file_does_not_hold_is_refused(self):
        with self.assertRaises(self.module.StudioError) as caught:
            self.studio.edit_settings([{"key": "lanes.small_new.enabled", "value": True}])
        self.assertEqual(caught.exception.status, 409)
        self.assertNotIn("small_new", self.radar_doc()["lanes"])

    def test_a_missing_key_in_a_section_the_file_has_is_refused_too(self):
        doc = self.radar_doc()
        doc["lanes"].setdefault("catalogue", {}).pop("enabled", None)
        with open(self.radar_file, "w", encoding="utf-8") as handle:
            json.dump(doc, handle)
        with self.assertRaises(self.module.StudioError) as caught:
            self.studio.edit_settings([{"key": "lanes.catalogue.enabled", "value": True}])
        self.assertEqual(caught.exception.status, 409)
        self.assertNotIn("enabled", self.radar_doc()["lanes"]["catalogue"])

    def test_a_setting_not_on_the_list_or_a_bad_value_is_refused(self):
        for change in ({"key": "enrich.model", "value": "x"}, {"key": "lanes.match.enabled", "value": "yes"},
                       {"key": "scoring.relevance_words.high", "value": ["Agent"]},
                       {"key": "scoring.relevance_words.high", "value": ["a", "a"]}):
            with self.assertRaises(self.module.StudioError) as caught:
                self.studio.edit_settings([change])
            self.assertEqual(caught.exception.status, 400, change)

    def test_a_change_the_loader_refuses_never_reaches_the_file(self):
        before = self.radar_doc()
        self.studio.edit_settings([{"key": "scoring.relevance_words.generic", "value": []}])  # allowed
        with self.assertRaises(self.module.StudioError):
            self.module.edit_settings_file(self.radar, self.radar_file, [("http.user_agent", "")], may_add=False)
        self.assertEqual(self.radar_doc()["http"], before["http"])

    def test_the_studios_own_settings_change_and_are_read_again(self):
        self.studio.edit_settings([{"key": "demand.sources.hacker_news", "value": True}])
        with open(self.settings_path, encoding="utf-8") as handle:
            self.assertTrue(json.load(handle)["demand"]["sources"]["hacker_news"])
        self.assertTrue(self.studio.settings["demand.sources.hacker_news"])

    def test_without_the_radars_file_named_interests_cannot_change(self):
        self.studio.settings["studio.radar_settings_path"] = None
        with self.assertRaises(self.module.StudioError) as caught:
            self.studio.edit_settings([{"key": "lanes.match.enabled", "value": False}])
        self.assertEqual(caught.exception.status, 409)
        self.assertFalse(self.studio.data()["editable"]["radar"])


class IdeaWriteTests(StudioCase):
    def test_a_new_idea_is_a_new_brief_file(self):
        idea = self.studio.create_idea("Hermes Notebook", "Notes that write themselves.", "Notes go stale.")
        self.assertEqual(idea["id"], "notebook")
        self.assertEqual(idea["file"], "08-hermes-notebook-idea.md")
        self.assertEqual(idea["problem"], "Notes go stale.")
        self.assertIn("notebook", [i["id"] for i in self.studio.data()["ideas"]])

    def test_the_same_name_twice_is_refused(self):
        self.studio.create_idea("Hermes Notebook", "", "")
        with self.assertRaises(self.module.StudioError) as caught:
            self.studio.create_idea("Hermes Notebook", "", "")
        self.assertEqual(caught.exception.status, 409)

    def test_taking_an_idea_back_moves_it_aside(self):
        idea = self.studio.create_idea("Hermes Notebook", "x", "")
        self.studio.remove_idea(idea["id"])
        self.assertFalse(os.path.exists(os.path.join(self.ideas, idea["file"])))
        self.assertTrue(os.path.exists(os.path.join(self.ideas, ".removed", idea["file"])))

    def test_only_an_idea_made_here_can_be_taken_back(self):
        with self.assertRaises(self.module.StudioError) as caught:
            self.studio.remove_idea("prism")
        self.assertEqual(caught.exception.status, 409)
        self.assertTrue(os.path.exists(os.path.join(self.ideas, "07-hermes-prism-idea.md")))


class LibraryTests(StudioCase):
    def test_long_front_matter_resolves_a_saved_repo_by_upstream_url(self):
        header = "---\ntitle: Friendly\nsummary: " + "x" * 2000 + "\nupstream_url: https://github.com/far/tool\n---\n"
        write(os.path.join(self.library, "friendly.md"), header)
        with patch.object(self.module, "LIBRARY_LOADED", 0):
            pages = self.studio.library.get(self.library, ["far/tool"])["pages"]
        self.assertIn(("friendly", "far/tool"), [(p["slug"], p["repo"]) for p in pages])

    def test_search_reaches_every_page_not_just_the_loaded_ones(self):
        self.module.LIBRARY_LOADED = 0
        pages = self.studio.library_search("agents")
        self.assertEqual([p["slug"] for p in pages], ["owner-repo1"])
        self.assertEqual(self.studio.library_search("x"), [])

    def test_merge_rejects_a_different_duplicate_than_the_selected_neighbor(self):
        def plan(*args):
            self.assertEqual(args[0], "plan")
            folder = args[args.index("--out") + 1]
            group = {"survivor": "repos/owner-dup.md", "removed": ["repos/Owner-Dup.md"]}
            write(os.path.join(folder, "plan.json"), json.dumps({"groups": [group]}))

        with patch.object(self.studio, "_library_tool", side_effect=plan), self.assertRaises(self.module.StudioError):
            self.studio.merge_pages("owner-dup", "owner-repo1")

    def test_a_merge_runs_the_library_tools_plan_approve_and_apply(self):
        calls = []

        def tool(*args):
            calls.append(args[0])
            if args[0] == "plan":
                out = args[args.index("--out") + 1]
                os.makedirs(out)
                with open(os.path.join(out, "plan.json"), "w", encoding="utf-8") as handle:
                    json.dump({"plan_id": "ab" * 32, "groups": [{"removed": ["repos/Owner-Dup.md"]}]}, handle)
                self.assertEqual(args[args.index("--keep") + 1], "owner-dup.md")
            return "applied 2 pages"

        self.studio._library_tool = tool
        answer = self.studio.merge_pages("owner-dup")
        self.assertEqual(calls, ["plan", "approve", "apply"])
        self.assertEqual(answer["removed"], ["Owner-Dup"])

    def test_a_refusal_from_the_real_library_tool_is_passed_on(self):
        with self.assertRaises(self.module.StudioError) as caught:
            self.studio.merge_pages("nobody-here")
        self.assertEqual(caught.exception.status, 409)

    def test_a_merge_the_tool_will_not_plan_says_why(self):
        def tool(*args):
            if args[0] == "plan":
                out = args[args.index("--out") + 1]
                os.makedirs(out)
                with open(os.path.join(out, "plan.json"), "w", encoding="utf-8") as handle:
                    json.dump({"plan_id": "cd" * 32, "groups": [], "review": [{"reason": "too_new"}]}, handle)
                return ""
            self.fail("nothing is approved or applied when nothing is planned")

        self.studio._library_tool = tool
        with self.assertRaises(self.module.StudioError) as caught:
            self.studio.merge_pages("owner-dup")
        self.assertIn("too_new", str(caught.exception))


class FakeAnswer(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class AgentTests(unittest.TestCase):
    def setUp(self):
        self.module = load_module("studio_agent", STUDIO, argv=[STUDIO], testcase=self)

    def agent(self, url="http://127.0.0.1:8642/v1/chat/completions"):
        return self.module.Agent({"studio.agent_url": url, "studio.agent_key_env": "K", "studio.agent_model": "m",
                                  "studio.agent_timeout": 5}, environ={"K": "secret"})

    def test_it_sends_the_question_and_scope_to_the_local_agent(self):
        seen = []

        def opener(request, timeout=None):
            seen.append((request.full_url, request.get_header("Authorization"), json.loads(request.data)))
            return FakeAnswer(json.dumps({"choices": [{"message": {"content": "Use **it** \u2014 now."}}]}).encode())

        answer = self.agent().ask("Is it good?", "Hermes Prism", {"idea": {"title": "Hermes Prism"}}, opener=opener)
        url, auth, body = seen[0]
        self.assertEqual((url, auth, body["model"]), ("http://127.0.0.1:8642/v1/chat/completions", "Bearer secret", "m"))
        self.assertIn("Hermes Prism", body["messages"][1]["content"])
        self.assertEqual(answer["html"], "<p>Use <strong>it</strong>, now.</p>")

    def test_only_local_path_spans_are_removed_from_keys_values_and_scope(self):
        keep = ["/review slash command", "*/5 cron", "</b> bold", "https://github.com/users/repo",
                "/v1/chat/completions"]
        self.assertEqual(self.module.without_notes(keep), keep)
        paths = ["file:///home/alice/x", "file:///C:/Users/alice/x", "/home/alice/x", "C:/Users/alice/x",
                 r"C:\Users\alice\x", r"\\server\alice\x", "~/alice/x", "/Volumes/alice/x"]
        for path in paths:
            with self.subTest(path=path):
                text = f"before path:{path}, after"
                self.assertEqual(self.module.without_notes(text), "before path:[private path], after")
        context = {"/home/alice/key": "read file:///home/alice/x then /review", "example": keep,
                   "cache_dir": "alice", "repo.note": "alice", 7: "seven"}
        clean = self.module.without_notes(context)
        self.assertEqual(clean, {"[private path]": "read [private path] then /review", "example": keep, 7: "seven"})

        def opener(request, timeout=None):
            prompt = json.loads(request.data)["messages"][1]["content"]
            self.assertNotIn("alice", prompt)
            self.assertIn("Asking about: Project [private path] today", prompt)
            self.assertIn("read [private path] then /review", prompt)
            for phrase in keep:
                self.assertIn(phrase, prompt)
            return FakeAnswer(b'{"choices":[{"message":{"content":"ok"}}]}')

        self.agent().ask("why?", "Project file:///C:/Users/alice/x today", context, opener=opener)

    def test_nested_notes_and_filesystem_locations_stay_private(self):
        def opener(request, timeout=None):
            self.assertNotIn(b"private-fixture", request.data)
            self.assertIn(b"owner/repo1", request.data)
            return FakeAnswer(b'{"choices":[{"message":{"content":"ok"}}]}')

        context = {"name": "owner/repo1", "nested": [{"note": "private-fixture", "notes": "private-fixture",
                   "local_installs.roots": ["private-fixture"], "cache_path": "private-fixture",
                   "extra": os.path.join(tempfile.gettempdir(), "private-fixture")}]}
        self.agent().ask("why?", "repo", context, opener=opener)

    def test_a_remote_address_is_never_used(self):
        for url in ("https://api.example.com/v1/chat", "http://10.0.0.5/v1", "http://127.0.0.1@evil.example/v1"):
            with self.assertRaises(self.module.StudioError) as caught:
                self.agent(url).ask("q", "s", {}, opener=lambda *a, **k: self.fail("sent"))
            self.assertEqual(caught.exception.status, 503)

    def test_a_proxy_in_the_environment_is_not_used_for_the_local_agent(self):
        seen = []

        class Agent(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                seen.append(self.path)
                raw = json.dumps({"choices": [{"message": {"content": "Hello."}}]}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Agent)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        dead = "http://127.0.0.1:9"
        saved = {k: os.environ.get(k) for k in ("http_proxy", "HTTP_PROXY", "no_proxy", "NO_PROXY")}
        os.environ.update(http_proxy=dead, HTTP_PROXY=dead, no_proxy="", NO_PROXY="")
        try:
            answer = self.agent(f"http://127.0.0.1:{server.server_address[1]}/v1/chat/completions").ask("q", "s", {})
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        self.assertEqual(answer["answer"], "Hello.")
        self.assertEqual(seen, ["/v1/chat/completions"])

    def test_not_set_up_says_so(self):
        agent = self.module.Agent({}, environ={})
        self.assertFalse(agent.status()["ready"])

    def test_a_failed_agent_is_an_error_not_an_answer(self):
        def opener(request, timeout=None):
            raise urllib.error.URLError("refused")
        with self.assertRaises(self.module.StudioError) as caught:
            self.agent().ask("q", "s", {}, opener=opener)
        self.assertEqual(caught.exception.status, 502)

    def test_send_to_build_returns_the_task_the_agent_filed(self):
        def opener(request, timeout=None):
            text = json.loads(request.data)["messages"][1]["content"]
            self.assertIn("Build: Hermes Prism", text)
            return FakeAnswer(json.dumps({"choices": [{"message": {"content": "Filed t_1a2b3c4d."}}]}).encode())
        task = self.agent().file_build({"title": "Hermes Prism", "file": "07.md"}, ["Spike"], opener=opener)
        self.assertEqual(task, "t_1a2b3c4d")

    def test_an_answer_with_no_task_id_is_not_a_filed_task(self):
        opener = lambda request, timeout=None: FakeAnswer(json.dumps({"choices": [{"message": {"content": "Sorry."}}]}).encode())
        with self.assertRaises(self.module.StudioError):
            self.agent().file_build({"title": "X"}, [], opener=opener)


if __name__ == "__main__":
    unittest.main()
