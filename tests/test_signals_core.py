"""Offline signal contracts including native Windows SQLite and URI handling."""

import json
import re
import sqlite3
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
try:
    import gitradar_signals_core as core
finally:
    sys.path.pop(0)


TODAY = date(2026, 5, 10)


class StoreTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "signals #50% & café.sqlite"

    def writer(self):
        db = core.open_writer(self.path)
        self.addCleanup(db.close)
        return db

    def test_concurrent_enrichment_prevents_stale_acknowledgment(self):
        db = self.writer()
        name = "org/tool"
        core.upsert_family(db, name, "pitch", dict(description_sha256="old", readme_pitch_sha256="initial"))
        core.acknowledge_curation(db, name, "old", "initial", "2026-01-01")
        core.upsert_family(db, name, "pitch", dict(description_sha256="new", readme_pitch_sha256="updated",
                                                  activity_changed_at="2026-01-02"))
        for desc, pitch in (("old", "updated"), ("new", "initial")):
            core.acknowledge_curation(db, name, desc, pitch, "2026-01-03")
            row = dict(db.execute("SELECT * FROM repo_signals").fetchone())
            self.assertEqual(row["curated_at"], "2026-01-01")
            self.assertEqual(row["curated_description_sha256"], "old")
            self.assertEqual(row["curated_readme_pitch_sha256"], "initial")
            self.assertEqual(core.classify_library_curation(row), "recurate")

    def test_curation_clock_survives_enrichment_and_later_pushes(self):
        db = self.writer()
        name = "org/tool"
        first, changed, pushed = "2026-01-01", "2026-01-02", "2026-01-03"
        desc = "Local retrieval for engineering teams and researchers"
        initial = core.compare_pitch({}, desc, "old pitch", first, first)
        self.assertEqual(core.classify_library_curation(initial), "seed")
        core.upsert_family(db, name, "pitch", initial)
        for key in (name, "org/missing"):
            core.acknowledge_curation(db, key, initial["description_sha256"], initial["readme_pitch_sha256"], first)
        self.assertEqual(db.execute("SELECT count(*) FROM repo_signals").fetchone()[0], 1)

        def update(description, pitch, when):
            row = dict(db.execute("SELECT * FROM repo_signals").fetchone())
            core.upsert_family(db, name, "pitch", core.compare_pitch(row, description, pitch, when, when))
            return dict(db.execute("SELECT * FROM repo_signals").fetchone())

        cosmetic = update(desc + ".", "old pitch", first)
        self.assertGreaterEqual(cosmetic["pitch_similarity"], 0.955)
        self.assertEqual(core.classify_library_curation(cosmetic), "current")
        self.assertEqual(core.classify_library_curation(update(desc, "replacement", changed)), "recurate")
        later = update(desc, "replacement", pushed)
        self.assertEqual(later["activity_kind"], "minor_or_code_push")
        self.assertEqual(later["activity_changed_at"], changed)
        self.assertEqual(later["curated_at"], first)
        self.assertEqual(core.classify_library_curation(later), "recurate")
        reverted = update(desc, "old pitch", pushed)
        self.assertEqual(core.classify_library_curation(reverted), "ack_equal")
        self.assertEqual(core.classify_library_curation(dict(reverted, curated_at=pushed)), "current")
        self.assertEqual(core.classify_library_curation(None), "skip")
        for change in (dict(overview_error="bad"), dict(pitch_error="bad"), dict(is_archived=1),
                       dict(lineage_kind="suspected_impersonator"), dict(description_sha256=None),
                       dict(readme_pitch_sha256="")):
            self.assertEqual(core.classify_library_curation(dict(later, **change)), "skip")

    def test_missing_corrupt_and_old_schema_are_empty(self):
        for reader in (core.read_repo_signals_map, core.read_latest_weekly_activity):
            self.assertEqual(reader(self.path), {})
            self.assertFalse(self.path.exists())
            self.path.write_bytes(b"corrupt" * 80)
            self.assertEqual(reader(self.path), {})
            self.path.unlink()
            db = sqlite3.connect(self.path)
            self.assertEqual(reader(self.path), {})
            db.executescript("CREATE TABLE repo_signals(repo_norm); CREATE TABLE weekly_activity(repo_norm);")
            db.close()
            self.assertEqual(reader(self.path), {})
            self.path.unlink()

    def test_exclusive_lock_fails_closed(self):
        db = sqlite3.connect(self.path)
        self.addCleanup(db.close)
        db.executescript(core.SCHEMA)
        db.execute("BEGIN EXCLUSIVE")
        self.assertEqual(core.read_repo_signals_map(self.path), {})
        self.assertEqual(core.read_latest_weekly_activity(self.path), {})

    def test_mount_rejected_before_mkdir(self):
        if sys.platform == "linux":
            with patch.object(Path, "mkdir") as mkdir, self.assertRaisesRegex(ValueError, "native local"):
                core.open_writer("/mnt/D/data/test.db")
            mkdir.assert_not_called()
        with patch.object(core.sys, "platform", "linux"), patch.object(core, "_windows_mount", return_value=True):
            with self.assertRaises(ValueError):
                core.open_writer(self.path)
            core.open_writer(self.path, allow_9p_for_tests=True).close()

    def test_wal_reader_sees_commit_and_computes_age_without_mutating_tier(self):
        db = self.writer()
        for pragma, expected in (("journal_mode", "wal"), ("user_version", 3), ("busy_timeout", 5000)):
            self.assertEqual(db.execute("PRAGMA " + pragma).fetchone()[0], expected)
        with db:
            core.upsert_family(db, "a/b", "vitality", {
                "last_commit_date": "2026-04-17", "vitality_tier": "active",
                "vitality_checked_at": "2026-04-19T00:00:00Z"})
        db.execute("BEGIN IMMEDIATE")
        db.execute("UPDATE repo_signals SET vitality_tier='new'")
        row = core.read_repo_signals_map(self.path, as_of=TODAY)["a/b"]
        self.assertEqual(row["days_since_last_commit"], 23)
        self.assertEqual(row["vitality_tier"], "active")
        self.assertFalse(row["vitality_stale"])
        self.assertTrue(core.read_repo_signals_map(self.path, as_of=TODAY, stale_after_days=20)["a/b"]["vitality_stale"])

    def test_partial_failure_and_reserved_columns(self):
        db = self.writer()
        db.execute("""INSERT INTO repo_signals
            (repo_norm, saturated, execution_doubt, hook, doubt, curated_at,
             curated_description_sha256, curated_readme_pitch_sha256, baseline_description_text)
            VALUES ('a/b', 1, 0, 'hook', 'doubt', 'then', 'one', 'two', 'text')""")
        core.upsert_family(db, "a/b", "tree", {"test_count": 9})
        core.upsert_family(db, "a/b", "pitch", {"pitch_error": "failure"})
        for key in ("saturated", "curated_at", "stars"):
            with self.assertRaises(ValueError):
                core.upsert_family(db, "a/b", "pitch", {key: None})
        row = db.execute("""SELECT saturated, execution_doubt, hook, doubt, curated_at,
                         curated_description_sha256, curated_readme_pitch_sha256,
                         baseline_description_text, test_count, pitch_error FROM repo_signals""").fetchone()
        self.assertEqual(tuple(row), (1, 0, "hook", "doubt", "then", "one", "two", "text", 9, "failure"))

    def test_snapshot_selects_one_generation_and_replay_is_idempotent(self):
        db = self.writer()
        with db:
            for name in ("a/b", "a/c"):
                core.upsert_family(db, name, "pitch", {"activity_kind": "new"})
            core.record_weekly(db, "first", ["a/b", "a/c"], "2026-04-01")
            core.record_weekly(db, "second", ["a/b"], "2026-04-08")
            core.upsert_family(db, "a/b", "pitch", {"activity_kind": "minor_or_code_push"})
            core.record_weekly(db, "second", ["a/b"], "2026-04-09")
        rows = core.read_latest_weekly_activity(self.path)
        self.assertEqual(list(rows), ["a/b"])
        self.assertEqual(rows["a/b"]["generation"], "second")
        self.assertEqual(rows["a/b"]["activity_kind"], "new")

    def test_snapshot_repairs_only_an_outage_reading(self):
        db = self.writer()
        with db:
            core.upsert_family(db, "a/b", "overview", {"overview_error": "failed"})
            core.record_weekly(db, "generation", ["a/b"], "first")
            core.upsert_family(db, "a/b", "overview", {"pushed_at": "push"})
            core.upsert_family(db, "a/b", "pitch", {
                "activity_kind": "minor_or_code_push", "pitch_similarity": 0.96,
                "description_ratio": 0.96, "readme_ratio": 1.0})
            core.record_weekly(db, "generation", ["a/b"], "second")
            core.upsert_family(db, "a/b", "pitch", {"activity_kind": "substantive_update"})
            core.record_weekly(db, "generation", ["a/b"], "third")
        self.assertEqual(core.read_latest_weekly_activity(self.path)["a/b"], {
            "generation": "generation", "repo_norm": "a/b", "pushed_at": "push",
            "activity_kind": "minor_or_code_push", "pitch_similarity": 0.96,
            "description_ratio": 0.96, "readme_ratio": 1.0, "recorded_at": "second"})

    def test_writer_does_not_swallow_previous_read_errors(self):
        db = self.writer()
        db.execute("DROP TABLE repo_signals")
        with self.assertRaises(sqlite3.OperationalError):
            core.load_previous(db, stale_after_days=21, as_of=TODAY)
        self.assertEqual(core.read_repo_signals_map(self.path), {})


    def test_v1_migration_preserves_curated_slots_and_is_repeatable(self):
        db = sqlite3.connect(self.path)
        db.executescript(core.SCHEMA.replace(core.V2_DEFINITIONS + ",", "").replace(core.V3_DEFINITIONS + ",", "") + """
            PRAGMA user_version=1;
            INSERT INTO repo_signals (repo_norm, stars, curated_description_sha256,
                curated_readme_pitch_sha256, curated_at, hook) VALUES ('a/b', 12, 'a', 'b', 'when', 'text');
        """)
        db.close()
        for _ in range(2):
            db = self.writer()
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 3)
            self.assertEqual(sum(row["partial"] for row in db.execute("PRAGMA index_list(repo_signals)")), 2)
            db.close()
            row = core.read_repo_signals_map(self.path)["a/b"]
            self.assertEqual([row[k] for k in ("stars", "curated_description_sha256",
                                              "curated_readme_pitch_sha256", "curated_at", "hook")],
                             [12, "a", "b", "when", "text"])
            self.assertTrue(all(row[k] is None for k in core.V2_COLUMNS))

    def test_legacy_readers_do_not_migrate_and_writer_fills_v3(self):
        for version in (1, 2):
            db = sqlite3.connect(self.path)
            schema = core.SCHEMA.split("CREATE TABLE IF NOT EXISTS repo_subjects")[0]
            schema = schema.replace(core.V3_DEFINITIONS + ",", "")
            if version == 1:
                schema = schema.replace(core.V2_DEFINITIONS + ",", "")
            db.executescript(schema + f"PRAGMA user_version={version};")
            db.execute("INSERT INTO repo_signals(repo_norm, stars) VALUES ('a/b', 42)")
            db.commit()
            db.close()
            before = self.path.read_bytes()
            row = core.read_repo_signals_map(self.path)["a/b"]
            self.assertEqual(row["stars"], 42)
            self.assertTrue(all(row[k] is None for k in core.V3_COLUMNS))
            self.assertEqual(core.read_repo_subjects_map(self.path), ({}, {}))
            self.assertEqual(core.read_subject_relations(self.path), [])
            self.assertEqual(self.path.read_bytes(), before)
            db = self.writer()
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 3)
            db.close()
            self.path.unlink()

    def test_discover_and_sidecar_subject_keys_agree(self):
        from test_gitradar import load_module
        discover = load_module("subject_parity", "scripts/gitradar-discover.py", testcase=self)
        valid = ["A/B", "A/B::.claude/Skills/Foo", "a/b::x.v2/y z", "a/b::" + "x"*160]
        invalid = [None, {}, "", "../..", "./b", "a/..", "a/b/c", " a/b", "a/b::x ",
                   "a/b:: x", "a/b::", "a/b::C:/x", "a/b:::x", "a/b::/x", "a/b::x/",
                   "a/b::x//y", "a/b::x/./y", "a/b::x/../y", "a/b::.gIT/x", "a/b::x/.git",
                   "a/b::x\\y", "a/b::x::y", "a/b::foo:bar", "a/b::skills/a:b", "a/b::x\nz", "a/b::" + "x"*161]
        for key in valid + invalid:
            with self.subTest(key=key):
                for module in (core, discover):
                    self.assertEqual(module.is_subject_key(key), key in valid)
                    self.assertEqual(module.canonical_subject_key(key), key.lower() if key in valid else None)
                self.assertEqual(core.parse_subject_key(key), discover.parse_subject_key(key))

    def test_subject_replacement_and_relation_ownership(self):
        db = self.writer()
        subject = dict(subdir="Skills/A", kind="skill", manifest_path="Skills/A/SKILL.md")
        key = "a/b::skills/a"
        with db:
            core.replace_repo_subjects(db, "a/b", "sha", [subject, dict(subject, subdir="skills/a")], "today")
            with self.assertRaises(sqlite3.IntegrityError):
                core.replace_repo_subjects(db, "a/b", "later", [dict(subject, kind=None)], "tomorrow")
            self.assertTrue(db.in_transaction)
        with self.assertRaises(sqlite3.IntegrityError):
            core.replace_repo_subjects(db, "a/b", "later", [dict(subject, manifest_path=None)], "tomorrow")
        self.assertFalse(db.in_transaction)
        by_repo, by_key = core.read_repo_subjects_map(self.path)
        self.assertEqual(by_repo["a/b"], [by_key[key]])
        self.assertEqual(core.read_repo_signals_map(self.path)["a/b"]["subjects_head_sha"], "sha")
        with db:
            core.upsert_subject_relation(db, key, "x/y", "redirects_to", provenance="human_curated", verified=1)
            core.upsert_subject_relation(db, key, "x/y", "redirects_to", provenance="detected_pointer")
            for target, kind, provenance in [(key.upper(), "redirects_to", "human_curated"),
                                             ("bad", "redirects_to", "human_curated"),
                                             ("x/y", "other", "human_curated"), ("x/y", "substitutes", "other")]:
                with self.assertRaises(ValueError):
                    core.upsert_subject_relation(db, key, target, kind, provenance=provenance)
        self.assertEqual(core.read_subject_relations(self.path)[0]["verified"], 1)
        with db:
            core.upsert_subject_relation(db, key, "x/y", "substitutes", provenance="detected_pointer", verified=1)
            row = db.execute("SELECT verified FROM subject_relations WHERE relation_type='substitutes'").fetchone()
            self.assertEqual(row[0], 0)
            self.assertEqual(core.delete_subject_relation(db, key, "x/y", provenance="detected_pointer"), 1)
            self.assertEqual(core.delete_subject_relation(db, key, "x/y", "redirects_to"), 1)
            core.replace_repo_subjects(db, "a/b", "new", [], "tomorrow")
        self.assertEqual(core.read_repo_subjects_map(self.path), ({}, {}))
        self.assertEqual(core.read_subject_relations(self.path), [])

    def test_id_collision_prefers_new_clean_identity_and_resolves_without_writing(self):
        db = self.writer()
        with db:
            for name, day in [("old/name", "01"), ("new/name", "02")]:
                core.upsert_family(db, name, "overview", dict(
                    github_repo_id=7, display_name=name.title(), overview_checked_at="2026-04-" + day))
            self.assertEqual(db.execute("SELECT canonical_repo FROM repo_signals WHERE repo_norm='old/name'")
                             .fetchone()[0], "new/name")
            db.execute("UPDATE repo_signals SET canonical_repo=NULL, lineage_kind=NULL")
            db.execute("""INSERT INTO repo_signals (repo_norm, github_repo_id, overview_checked_at, overview_error)
                          VALUES ('error/name', 7, '2026-05-01', 'unavailable')""")
        rows = core.read_repo_signals_map(self.path)
        for alias in ("old/name", "error/name"):
            self.assertEqual(rows[alias]["canonical_display_name"], "New/Name")
            self.assertEqual(rows[alias]["lineage_kind"], "renamed_or_transferred")
        self.assertEqual(db.execute("SELECT count(canonical_repo) FROM repo_signals").fetchone()[0], 0)

    def test_collision_ties_prefer_matching_display_then_lexical_name(self):
        rows = {name: dict(github_repo_id=1, display_name=display, overview_checked_at="2026-01-01")
                for name, display in [("c/a", "C/A"), ("a/a", "Old/A"), ("b/a", "B/A")]}
        core._resolve_lineage_map(rows)
        self.assertEqual(rows["a/a"]["canonical_repo"], "b/a")
        self.assertEqual(rows["c/a"]["canonical_repo"], "b/a")

    def test_newer_old_name_repairs_only_a_stale_sibling_redirect(self):
        for redirect, expected in [("old/tool", None), ("another/tool", "another/tool")]:
            rows = {
                "new/tool": dict(github_repo_id=1, display_name="New/Tool", overview_checked_at="2026-01-01",
                                 lineage_kind="renamed_or_transferred", canonical_repo=redirect),
                "old/tool": dict(github_repo_id=1, display_name="New/Tool", overview_checked_at="2026-01-02"),
            }
            core._resolve_lineage_map(rows)
            self.assertEqual(rows["new/tool"]["canonical_repo"], expected)
            self.assertEqual(rows["old/tool"]["canonical_repo"], expected or "new/tool")

    def test_renamed_fork_or_clone_never_becomes_an_upstream_alias(self):
        for kind in ("trivial_fork", "shadow_clone"):
            rows = {"spam/tool": dict(lineage_kind="renamed_or_transferred", canonical_repo="spam-org/tool"),
                    "spam-org/tool": dict(lineage_kind=kind, canonical_repo="legit/tool")}
            core._resolve_lineage_map(rows)
            self.assertEqual(rows["spam/tool"]["canonical_repo"], "legit/tool")
            self.assertEqual(rows["spam/tool"]["lineage_kind"], kind)

    def test_renamed_impersonator_inherits_quarantine_and_missing_parent_fields(self):
        rows = {"old/tool": dict(lineage_kind="renamed_or_transferred", canonical_repo="copy/tool",
                                 parent_stars=0),
                "copy/tool": dict(lineage_kind="suspected_impersonator", parent_repo="source/tool",
                                  parent_display_name="Source/Tool", parent_stars=800)}
        core._resolve_lineage_map(rows)
        old = rows["old/tool"]
        self.assertEqual(old["lineage_kind"], "suspected_impersonator")
        self.assertIsNone(old["canonical_repo"])
        self.assertIsNone(old["canonical_display_name"])
        self.assertEqual((old["parent_repo"], old["parent_display_name"], old["parent_stars"]),
                         ("source/tool", "Source/Tool", 0))

    def test_cycle_longer_than_display_limit_resets_every_entry(self):
        rows = {name: dict(lineage_kind="renamed_or_transferred", canonical_repo=target)
                for name, target in [("e/e", "a/a"), ("a/a", "b/b"), ("b/b", "c/c"),
                                     ("c/c", "d/d"), ("d/d", "a/a")]}
        core._resolve_lineage_map(rows)
        for row in rows.values():
            self.assertEqual(row["lineage_kind"], "canonical")
            self.assertIsNone(row["canonical_repo"])
            self.assertIsNone(row["canonical_display_name"])

    def test_first_non_rename_edge_supplies_the_kind_at_the_final_target(self):
        rows = {"old/tool": dict(lineage_kind="renamed_or_transferred", canonical_repo="copy/tool"),
                "copy/tool": dict(lineage_kind="shadow_clone", canonical_repo="fork/tool"),
                "fork/tool": dict(lineage_kind="trivial_fork", canonical_repo="source/tool")}
        core._resolve_lineage_map(rows)
        for name in ("old/tool", "copy/tool"):
            self.assertEqual(rows[name]["lineage_kind"], "shadow_clone")
            self.assertEqual(rows[name]["canonical_repo"], "source/tool")

    def test_three_hops_and_cycle(self):
        rows = {name: dict(lineage_kind="shadow_clone", canonical_repo=target) for name, target in
                [("a/a", "b/b"), ("b/b", "c/c"), ("c/c", "d/d"), ("d/d", "e/e"),
                 ("x/x", "y/y"), ("y/y", "x/x")]}
        core._resolve_lineage_map(rows)
        self.assertEqual(rows["a/a"]["canonical_repo"], "d/d")
        self.assertEqual(rows["b/b"]["canonical_repo"], "e/e")
        for name in ("x/x", "y/y"):
            self.assertEqual(rows[name]["lineage_kind"], "canonical")
            self.assertIsNone(rows[name]["canonical_repo"])


class LineageTests(unittest.TestCase):
    def test_post_creation_days_and_fork_rules(self):
        commits = [{"committedDate": day} for day in
                   ("2025-01-01", "2026-05-01", "2026-05-02", "2026-05-03T01:00:00+02:00", "2030-01-01")]
        days = core.post_create_commit_days(commits, "2026-05-01", TODAY)
        self.assertEqual(days, 1)
        self.assertEqual(core.post_create_commit_days(commits, "bad", TODAY), 0)
        parent = dict(nameWithOwner="Source/Repo", isArchived=True, stargazerCount=900,
                      defaultBranchRef={"target": {"oid": "base"}})
        fork = dict(is_fork=True, head_sha="new", stars=10, post_fork_commit_days=days, vitality_tier="active")

        def classify(**changes):
            return core.classify_lineage("other/repo", dict(fork, **changes), {"parent": parent}, [], "", TODAY)

        self.assertEqual(classify()["lineage_kind"], "trivial_fork")
        self.assertEqual(classify(post_fork_commit_days=2)["lineage_kind"], "meaningful_fork")
        self.assertEqual(classify(post_fork_commit_days=5, head_sha="base")["lineage_kind"], "trivial_fork")
        parent.update(isArchived=False)
        self.assertEqual(classify(post_fork_commit_days=5, fork_count=3)["lineage_kind"], "meaningful_fork")
        self.assertEqual(classify(post_fork_commit_days=2, stars=450)["lineage_kind"], "meaningful_fork")
        parent["parent"] = dict(nameWithOwner="Original/Repo", stargazerCount=1000)
        self.assertEqual(classify()["canonical_repo"], "original/repo")

    def test_search_batches_exact_names_and_alias_errors(self):
        request = Mock(return_value={"data": {"s0": {"nodes": [{"nameWithOwner": "Test/Prism"},
                                                                {"nameWithOwner": "Test/PrismPlus"}, None]},
                                               "s1": {"nodes": []}}, "errors": [{"path": ["s1"]}]})
        graph = core.GraphQL(request)
        results = graph.upstream_searches(["prism", "prism", *[f"name{i}" for i in range(10)]])
        self.assertEqual([call.args[0].count("search(") for call in request.call_args_list], [4, 4, 3])
        self.assertEqual(results["prism"], [{"nameWithOwner": "Test/Prism"}])
        self.assertIsInstance(results["name0"], core.FetchError)
        graph.failures = 3
        self.assertIsInstance(graph.upstream_searches(["prism"])["prism"], core.FetchError)
        self.assertEqual(request.call_count, 3)

    def test_search_splits_isolate_one_failure_and_reindex_both_halves(self):
        for status in (502, 503, 504, "timeout"):
            with self.subTest(status=status):
                batches = []
                failures = []

                def request(query):
                    pairs = re.findall(r'(s\d+): search\(query: "(\w+) in:name', query)
                    self.assertEqual([alias for alias, _ in pairs], [f"s{i}" for i in range(len(pairs))])
                    names = [name for _, name in pairs]
                    batches.append(names)
                    failures.append(graph.failures)
                    if len(names) > 1 or names == ["bad"]:
                        raise core.FetchError("retry", status)
                    return {"data": {"s0": {"nodes": [{"nameWithOwner": f"source/{names[0]}"}]}}}

                graph = core.GraphQL(request)
                results = graph.upstream_searches(["bad", "one", "two", "three"])
                self.assertEqual(batches, [["bad", "one", "two", "three"], ["bad", "one"], ["bad"], ["one"],
                                           ["two", "three"], ["two"], ["three"]])
                self.assertEqual(failures, [0, 0, 0, 1, 0, 0, 0])
                self.assertEqual(results["bad"].status, status)
                for name in ("one", "two", "three"):
                    self.assertEqual(results[name], [{"nameWithOwner": f"source/{name}"}])
                self.assertEqual(graph.failures, 0)

    def test_neither_nor_excludes_both_negated_attributions(self):
        text = "neither a fork of first/tool nor a mirror of second/tool. Fork of third/tool"
        self.assertEqual(list(core.attributions("me/tool", text, "")), ["third/tool"])

    def test_negated_attributions_do_not_hide_later_positive_matches(self):
        for prefix in ("This is not the", "no longer a", "isn’t a", "aren’t", "wasn't a", "neither a", "never a"):
            with self.subTest(prefix=prefix):
                text = f"{prefix} fork of first/tool. Mirror of second/tool"
                self.assertEqual(list(core.attributions("me/tool", text, "")), ["second/tool"])
                self.assertEqual(list(core.attributions("me/tool", "", text)), ["second/tool"])

    def test_dominance_requires_affinity_and_direct_attribution_requires_a_verified_repo(self):
        row = dict(repo_created_at="2026-01-01", github_repo_id=1, stars=25, language="Rust")
        for name, target, text, original, expected in [
            ("yyexee/crawl4ai", "unclecode/crawl4ai", "Spider crawler", "Headless crawler", "shadow_clone"),
            ("apisanddebug09/vllm", "vllm-project/vllm", "Inference serving", "GPU serving inference", "shadow_clone"),
            ("alice/prism", "PrismJS/prism", "Rust storage engine", "Highlight syntax in JS", "canonical"),
            ("alice/prism", "PrismJS/prism", "Not a fork of PrismJS/prism", "Highlight syntax in JS", "canonical"),
            ("alice/service", "fastapi/fastapi", "based on fastapi/fastapi", "API", "canonical"),
            ("alice/service", "fastapi/fastapi", "mirror of fastapi/fastapi", "API", "shadow_clone"),
        ]:
            upstream = dict(nameWithOwner=target, databaseId=2, stargazerCount=5000, createdAt="2020-01-01",
                            description=original, primaryLanguage={"name": "JS" if name == "alice/prism" else "Rust"})
            result = core.classify_lineage(name, dict(row, description_text=text), {}, [upstream], "", TODAY)
            self.assertEqual(result["lineage_kind"], expected, name)
            self.assertEqual(result["canonical_repo"], target.lower() if expected == "shadow_clone" else None)

    def test_quarantine_keeps_parent_for_diagnostics_and_rename_takes_precedence(self):
        row = dict(is_fork=False, tree_truncated=False, owner_created_at=TODAY.isoformat(), owner_followers=4,
                   fork_count=0, commit_count=15, stars=50, repo_created_at="2026-01-01")
        upstream = dict(nameWithOwner="Source/Toolbox", stargazerCount=9000, createdAt="2020-01-01")
        for candidates, pitch, changes in [([], "", {}), ([upstream], "fork of source/toolbox", {}),
                                           ([upstream], "adapted from a trending project", {"owner_followers": 50}),
                                           ([upstream], "mirror of source/toolbox", {"commit_count": 30})]:
            current = dict(row, **changes)
            result = core.classify_lineage("copy/toolbox", current, {}, candidates, pitch, TODAY)
            self.assertEqual(result["lineage_kind"], "suspected_impersonator")
            self.assertIsNone(result["canonical_repo"])
            self.assertEqual(result["parent_repo"], "source/toolbox" if candidates else None)
            self.assertIn("suspected_impersonator", json.loads(core.credibility(dict(current, **result), TODAY)[0]))
        moved = core.classify_lineage("old/name", row, {"nameWithOwner": "New/Name"}, [], "", TODAY)
        self.assertEqual((moved["lineage_kind"], moved["canonical_repo"]), ("renamed_or_transferred", "new/name"))



class VitalityTests(unittest.TestCase):
    def tier(self, age, days, truncated=False):
        commits = [{"committedDate": (TODAY - timedelta(days=d)).isoformat()} for d in days]
        return core.vitality(commits, TODAY - timedelta(days=age), TODAY, truncated)["vitality_tier"]

    def test_tier_boundaries(self):
        self.assertEqual(self.tier(9, [0, 2, 4]), "active")
        self.assertEqual(self.tier(9, [0]), "new")
        self.assertEqual(self.tier(10, [10, 4]), "one-burst")
        self.assertEqual(self.tier(37, [30, 29]), "maintained")
        self.assertEqual(self.tier(38, [31, 30]), "gone-quiet")
        self.assertEqual(self.tier(500, [14, 1, 0]), "maintained")
        self.assertEqual(self.tier(500, [13, 1, 0], True), "active")
        self.assertEqual(self.tier(500, [1], True), "unknown")
        self.assertEqual(self.tier(500, []), "unknown")

    def test_utc_days_deduplicated_future_excluded(self):
        commits = [{"committedDate": stamp, "author": {"user": {"login": author}}}
                   for stamp, author in [("2026-05-11T01:00:00+02:00", "one"),
                                         ("2026-05-10T23:00:00Z", "one"),
                                         ("2026-05-11T01:00:00Z", "two")]]
        result = core.vitality(commits, "2025-01-01", TODAY)
        self.assertEqual(result["last_commit_date"], "2026-05-10")
        self.assertEqual(result["commit_days_total"], 1)
        self.assertEqual(result["author_count"], 1)

    def test_only_missing_repositories_receive_permanent_status(self):
        request = Mock(return_value={
            "data": {"r0": None, "r1": None, "r2": None, "r3": None, "r4": {"ok": True}},
            "errors": [{"path": ["r0"], "type": "NOT_FOUND"}, {"path": ["r2"], "type": "INTERNAL"},
                       {"path": ["r3"], "type": "NOT_FOUND"}, {"path": ["r3"], "type": "SERVICE_UNAVAILABLE"}],
        })
        results = core.GraphQL(request).batch(dict.fromkeys([f"a/r{i}" for i in range(6)], "nameWithOwner"))
        self.assertEqual(results["a/r4"], {"ok": True})
        for i in (0, 1, 2, 3, 5):
            error = results[f"a/r{i}"]
            self.assertEqual(str(error), "GraphQL repository unavailable")
            self.assertEqual(error.status, "not_found" if i in (0, 1) else None)

    def test_graphql_split_partial_alias_and_circuit_breaker(self):
        for status in (502, 503, 504, "timeout"):
            request = Mock(side_effect=[core.FetchError("retry", status),
                                        {"data": {"r0": {"ok": True}}},
                                        {"data": {"r0": {}, "r1": {"ok": True}},
                                         "errors": [{"path": ["r0", "licenseInfo"]}]}])
            graph = core.GraphQL(request)
            rows = graph.batch(dict.fromkeys(["a/b", "a/c", "a/d"], "createdAt"))
            self.assertEqual(request.call_count, 3)
            self.assertEqual(rows["a/b"], rows["a/d"])
            self.assertIsInstance(rows["a/c"], core.FetchError)
            self.assertEqual(graph.failures, 0)
        request = Mock(side_effect=core.FetchError("failed", 500))
        graph = core.GraphQL(request)
        for _ in range(5):
            graph.batch({"a/b": "createdAt"})
        self.assertEqual(request.call_count, 3)

    def test_history_cap_repeated_cursor_and_head_change(self):
        def page(oid):
            history = {"nodes": [], "pageInfo": {"hasNextPage": True, "endCursor": "again"}}
            return {"data": {"r0": {"defaultBranchRef": {"target": {"oid": oid, "history": history}}}}}

        for other, reason in (("a", "cursor"), ("b", "head")):
            request = Mock(side_effect=[page("a"), page(other)])
            result = core.GraphQL(request).histories({"a/b": "a"}, "2026-01-01", 5)
            self.assertIn(reason, str(result["a/b"]))
            self.assertIn('after: "again"', request.call_args.args[0])
        request = Mock(return_value=page("a"))
        self.assertEqual(core.GraphQL(request).histories({"a/b": "a"}, "2026-01-01", 1)["a/b"], ([], True))


class SignalRulesTests(unittest.TestCase):
    def test_library_identity_precedence_and_normalization(self):
        for fields, expected in [
            ({"title": "A/B", "upstream_url": "https://github.com/c/d"}, "a/b"),
            ({"title": "A/B", "upstream_url": "https://example.org/c/d"}, "a/b"),
            ({"repo_full_name": "C/D.git", "repo_url": "https://example.org/c/d"}, "c/d"),
            ({"title": "ordinary title", "repo_full_name": "A/B", "full_name": "c/d"}, "a/b"),
            ({"full_name": "A/B", "repo": "c/d"}, "a/b"),
            ({"repo": "A/B"}, "a/b"),
            ({"repo_url": "https://github.com/A/B.git/"}, "a/b"),
            ({"upstream_url": "https://github.com/A/B/?query#anchor"}, "a/b"),
            ({"upstream_url": "https://github.com/A/B.git#anchor"}, "a/b"),
            ({"github_url": "https://github.com/A/B"}, "a/b"),
            ({"url": "https://github.com/A/B"}, "a/b"),
            ({"upstream_url": "https://github.com.example.org/A/B"}, None),
            ({"repo_url": "https://example.org/A/B", "url": "https://github.com/A/B"}, None),
            ({"title": "unknown/abc"}, None),
            ({"repo_url": "https://github.com/UNKNOWN/repo"}, None),
            ({"title": "A/..", "repo": "A/B/C"}, None),
        ]:
            with self.subTest(fields=fields):
                self.assertEqual(core.resolve_library_repo(fields), expected)

    def test_windows_negations_wsl_and_positive_support(self):
        for text, expected in [
            ("Not supported on Windows.", "unknown"),
            ("Does not run on Windows.", "unknown"),
            ("Not yet tested on Windows", "unknown"),
            ("Doesn't work on Windows", "unknown"),
            ("Linux only. On Windows use WSL.", "linux-or-wsl"),
            ("On Windows, use WSL", "linux-or-wsl"),
            ("Windows Subsystem for Linux ... systemd", "linux-or-wsl"),
            ("Windows Subsystem for Linux", "unknown"),
            ("A tool for Windows users", "windows-ok"),
            ("Supports Windows", "windows-ok"),
        ]:
            with self.subTest(text=text):
                self.assertEqual(core.practicality([], [], text, "")[0], expected)

    def test_new_is_one_observation_but_changes_stay_visible(self):
        previous = {}
        observations = [
            ("start", "p", "new"), ("start", "p", "unchanged"), ("start", "p", "unchanged"),
            ("rewrite", "p", "substantive_update"), ("rewrite", "p", "substantive_update"),
            ("rewrite", "q", "minor_or_code_push"), ("rewrite", "q", "minor_or_code_push"),
        ]
        for index, (pitch, push, expected) in enumerate(observations):
            fields = core.pitch_diff(previous, "desc", pitch, push, str(index))
            self.assertEqual(fields["activity_kind"], expected)
            previous.update(fields, pushed_at=push)

    def test_failed_first_measurement_does_not_invent_scores(self):
        row = dict(stars=3000, commit_count=2, is_fork=0, is_archived=0, has_license=1,
                   tree_truncated=0, test_count=0, owner_created_at="2020-01-01")
        for failed in (dict(vitality_error="timeout"), dict(tree_error="timeout", test_count=None,
                                                             vitality_tier="active")):
            self.assertIsNone(core.readiness_score({**row, **failed}))
            self.assertEqual(core.credibility({**row, **failed}, TODAY), (None, 0.0))

    def test_tree_blob_patterns(self):
        tests = ["tests/a", "test/a", "eval/a", "evals/a", "__tests__/a", "spec/a",
                 "e2e/a", "pkg/test_x.py", "x_test.go", "x.test.js", "a.spec.ts", "evals.json"]
        others = ["other/skill.md", ".plugin/plugin.json", "plugin.yaml", "latest/a", "foo.test.js/data"]
        tree = [{"type": "blob", "path": path} for path in tests + others]
        tree.append({"type": "tree", "path": "tests/nested"})
        paths, counts = core.tree_stats({"tree": tree, "truncated": True})
        self.assertEqual(len(paths), len(tests + others))
        self.assertEqual(counts, {"tree_truncated": 1, "test_count": len(tests), "skill_count": 1,
                                  "script_count": 4, "plugin_manifest_count": 2})

    def test_cache_requires_successful_nonempty_push(self):
        for pushed in (None, "", "date"):
            row = {"tree_pushed_at": pushed}
            self.assertEqual(core.tree_cached(row, pushed), bool(pushed))
            row["tree_error"] = "failed"
            self.assertFalse(core.tree_cached(row, pushed))

    def test_link_counts(self):
        link = '<https://api.github.com/example?page=2>; rel="next", <https://api.github.com/example?page=42&per_page=1>; rel="last"'
        self.assertEqual(core.link_count("commits", 200, link, []), 42)
        for endpoint in ("commits", "contributors"):
            for body in ([], [{}]):
                self.assertEqual(core.link_count(endpoint, 200, None, body), len(body))
            for status in (403, 500):
                self.assertIsNone(core.link_count(endpoint, status, None, []))
            self.assertIsNone(core.link_count(endpoint, 200, "bad", []))
        self.assertEqual(core.link_count("commits", 409, None, None), 0)
        self.assertEqual(core.link_count("contributors", 204, None, None), 0)

    def test_cautions_and_extreme_penalty(self):
        row = dict(stars=1001, commit_count=5, test_count=0, tree_truncated=0, is_fork=1,
                   is_archived=1, has_license=0, vitality_tier="maintained", owner_created_at="2026-05-01")
        flags, penalty = core.credibility(row, TODAY)
        self.assertEqual(penalty, 25)
        self.assertEqual(json.loads(flags), ["no_license", "no_tests_detected", "is_fork",
                                             "archived", "new_owner_account", "high_star_commit_ratio"])
        for change in (dict(stars=1000), dict(commit_count=6), dict(test_count=1), dict(vitality_tier="new")):
            self.assertEqual(core.credibility({**row, **change}, TODAY)[1], 0)
        for change in (dict(tree_truncated=1), dict(commit_count=None), dict(overview_error="failure")):
            self.assertEqual(core.credibility({**row, **change}, TODAY), (None, 0.0))
        row.update(stars=30, test_count=1, is_archived=0, is_fork=0, has_license=1, owner_created_at="2025-01-01")
        self.assertEqual(core.credibility(row, TODAY), ("[]", 0.0))

    def test_normalization_and_sticky_baseline(self):
        readme = "<!-- hidden\ncomment -->[![badge](img)](link)\n# [Tool](link)\nDisclosure: boilerplate\nA  pitch"
        self.assertEqual(core.readme_pitch(readme), "Tool A pitch")
        first = core.pitch_diff({}, "a" * 200, "x" * 2500, "p", "first")
        self.assertEqual(len(first["baseline_readme_pitch_text"]), 2000)
        self.assertEqual(first["activity_kind"], "new")
        first["pushed_at"] = "p"
        minor = core.pitch_diff(first, "a" * 191 + "b" * 9, "x" * 2000, "p", "second")
        self.assertEqual(minor["description_ratio"], 0.955)
        self.assertNotIn("baseline_set_at", minor)
        changed = core.pitch_diff({**first, **minor}, "a" * 190 + "b" * 10, "x" * 2000, "p", "third")
        self.assertEqual(changed["activity_kind"], "substantive_update")
        self.assertEqual(changed["pitch_similarity"], 0.95)
        old = {**first, **changed}
        sticky = core.pitch_diff(old, old["baseline_description_text"], "x" * 2000, "p", "fourth")
        self.assertEqual(sticky["activity_kind"], "substantive_update")
        self.assertNotIn("baseline_set_at", sticky)
        push = core.pitch_diff(old, old["baseline_description_text"], "x" * 2000, "q", "fifth")
        self.assertEqual(push["activity_kind"], "minor_or_code_push")
        self.assertEqual({**old, **push}["activity_changed_at"], "third")
        rewrite = core.pitch_diff(old, old["baseline_description_text"], "", "p", "sixth")
        self.assertEqual(rewrite["readme_ratio"], 0)
        self.assertEqual(rewrite["activity_kind"], "substantive_update")

    def test_interest_only_and_readiness(self):
        stack = dict(languages={"python": 3}, frameworks={"web": 5}, topic_bonus=2, ecosystem_keywords=["cli"])
        repo = dict(language="Python", topics=["web"], description="a CLI")
        self.assertEqual(core.relevance_score(repo, stack), 100)
        self.assertEqual(core.relevance_score(dict(repo, topics=[], stars=500, license="MIT"), stack), 50)
        self.assertIsNone(core.relevance_score({"stars": 55}, stack))
        self.assertIsNone(core.readiness_score({"vitality_tier": "unknown"}))
        for tier, points in (("active", 35), ("new", 20), ("maintained", 30), ("gone-quiet", 10), ("one-burst", 8)):
            row = dict(vitality_tier=tier)
            self.assertEqual(core.readiness_score(row), points)
            row.update(test_count=1, has_license=1, is_archived=0, baseline_readme_pitch_text="yes", star_farm_penalty=25)
            self.assertEqual(core.readiness_score(row), points + 40)

    def test_practicality_requires_positive_evidence(self):
        for path, text, platform, cost in [
            ("tool.py", "", "unknown", "unknown"),
            ("tool.py", "no Windows support", "unknown", "unknown"),
            ("Package.swift", "systemd requires CUDA", "macos-only", "hardware"),
            ("install.ps1", "systemd offline", "windows-ok", "self-contained"),
            ("app.xcodeproj/file", "requires a paid API key", "macos-only", "paid-api"),
            ("tool", "wayland requires a hosted account", "linux-or-wsl", "external-service"),
            ("tool", "cross-platform CLI requires a paid API key with local fallback", "windows-ok", "self-contained"),
        ]:
            self.assertEqual(core.practicality([path], [], text, ""), (platform, cost))
