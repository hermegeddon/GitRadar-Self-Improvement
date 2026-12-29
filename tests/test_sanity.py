"""Offline sanity checks against the practice fixtures and local index shapes."""

import json
import sqlite3
import struct
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
with patch.object(sys, "path", [str(ROOT / "scripts"), *sys.path]):
    import gitradar_sanity as sanity

NOW = "2025-04-01T00:00:00Z"
START = "2025-01-01T00:00:00Z"
REJECT = {"verdict": "irrelevant", "at": START}
USEFUL = {"verdict": "useful"}
LURE = {"lineage_kind": "suspected_impersonator"}
ARCHIVE = {"is_archived": 1}


def rename(name):
    return {"lineage_kind": "renamed_or_transferred", "canonical_repo": name}


class SanityTests(unittest.TestCase):
    def test_practice_canaries(self):
        path = ROOT / "bench/practice/canaries.json"
        cases = json.loads(path.read_text(encoding="utf-8"))["sanity_canaries"]
        self.assertEqual(8, len(cases))
        for case in cases:
            inputs = case["inputs"]
            outcomes, signals = inputs["outcomes"], inputs["signals"]
            marks = {e["finding"]: dict(e, verdict=e["state"]) for e in outcomes["events"].values()}
            for check in case["checks"]:
                key = check["target"]
                with self.subTest(case=case["id"], target=key):
                    report = sanity.run_sanity_check(target=key, **inputs)
                    eligible = sanity.is_eligible_positive(key, marks=marks, signals_map=signals)
                    self.assertIs(eligible, report["eligible_positive"])
                    self.assertIs(type(report["stale_recheck_suggested"]), bool)
                    for field, expected in check["expected"].items():
                        if field == "repo_or_child_matches":
                            self.assertEqual(expected, [{"finding": r["finding"]} for r in report[field]])
                        else:
                            self.assertIs(expected, report[field])
                    if "stale_recheck_suggested" in check["expected"]:
                        stale, _ = sanity.evaluate_staleness(
                            marks[key], outcomes["verdict_meta"][key], signals[key], now=inputs["now"])
                        self.assertIs(report["stale_recheck_suggested"], stale)

    def test_normalization(self):
        cases = {
            "Org/Repo": "org/repo",
            "Org/Repo::Skill": "org/repo::skill",
            "Org/Repo::.claude/skills/Foo": "org/repo::.claude/skills/foo",
            "https://github.com/Org/Repo.git?q=1#ref": "org/repo",
            "https://github.com/Org/Repo/tree/dev/A/B": "org/repo::a/b",
            "https://github.com/Org/Repo/blob/dev/A/SKILL.md#title": "org/repo::a",
            "https://github.com/Org/Repo/blob/dev/A/plugin.json": "org/repo::a/plugin.json",
            "https://www.skills.sh/Org/Repo/Foo": "org/repo::foo",
            "skills.sh/Org/Repo/Foo": "org/repo::foo",
        }
        for raw, key in cases.items():
            with self.subTest(raw=raw):
                target = sanity.normalize_sanity_target(raw)
                self.assertEqual(raw, target["raw"])
                self.assertIsNone(target["error"])
                self.assertEqual(key, target["normalized_key"])
                self.assertEqual("org/repo", target["repo_norm"])
                self.assertEqual(key.partition("::")[2] or None, target["subdir"])
                self.assertEqual("subject" if "::" in key else "repo", target["kind"])

    def test_reject_malformed_targets(self):
        invalid = [None, "", "a", " a/b", "a/b ", "a/b/c", "a/b::", "a/b::.", "a/b::../x",
                   "a/b::x/./a", "a/b::/x", "a/b::x/", "a/b::a//b", "a/b::a\\b",
                   "a/b::x:y", "a/b::foo:bar", "a/b::x y", "a/b::foo/.git",
                   "https://example.invalid/a/b", "https://github.com@other.invalid/a/b",
                   "https://skills.sh/a/b", "skills.sh/a/b/c/d", "https://[bad/a/b"]
        invalid.extend("https://github.com/a/b/" + suffix for suffix in
                       ("issues", "pull/1", "gist", "tree/main", "tree/../x", "blob/x/%2e%2e/c",
                        "tree/main/%2Fx", "tree/main/x%20y", "tree/main/x%3Ay", "blob/main/a//b"))
        for raw in invalid:
            with self.subTest(raw=raw):
                self.assertTrue(sanity.normalize_sanity_target(raw)["error"])
                report = sanity.run_sanity_check(raw)
                self.assertEqual("invalid", report["state"])
                self.assertIs(report["eligible_positive"], False)

    def test_legacy_events_precedence_and_malformed_sections(self):
        data = {"events": {"A/B|irrelevant": {"source": "studio", "last_at": START},
                           "a/b|useful": {"last_at": NOW}, "bad": [], "x/y": {"state": []}},
                "notes": {"a/b": {"text": "reviewed"}},
                "verdict_meta": {"a/b": dict(USEFUL, reason_code="off_topic", recorded_at=NOW)}}
        exact = sanity.run_sanity_check("a/b", outcomes=data)["exact_match"]
        self.assertEqual("irrelevant", exact["verdict"])
        self.assertEqual("reviewed", exact["note"])
        self.assertIsNone(exact["reason_code"])
        for bad in (None, [], {"events": None, "notes": 2, "verdict_meta": ["bad"]}):
            self.assertEqual("clear", sanity.run_sanity_check("a/b", outcomes=bad)["state"])

    def test_raw_metadata_and_deferrals(self):
        data = {"events": {"a/b|irrelevant": {"last_at": START}},
                "deferrals": {"a/b": {"until": "2025-02-01"}, "c/d": {"until": ["invalid"]}},
                "verdict_meta": {"a/b": {"verdict": "irrelevant", "recorded_at": START,
                                         "head_sha": "abcdef1", "reason_code": "maturity"}}}
        signal = {"a/b": {"head_sha": "abcdef2"}}
        exact = sanity.run_sanity_check("a/b", outcomes=data, signals=signal, now=NOW)["exact_match"]
        self.assertEqual("maturity", exact["reason_code"])
        self.assertEqual("abcdef1", exact["head_sha"])
        self.assertTrue(exact["stale_recheck_suggested"])
        self.assertEqual("2025-02-01", exact["deferral"]["until"])
        self.assertIsNone(sanity.run_sanity_check("c/d", outcomes=data)["exact_match"])
        data["verdict_meta"]["a/b"]["head_sha"] = ["malformed"]
        self.assertFalse(sanity.run_sanity_check("a/b", outcomes=data, signals=signal,
                                                 now=NOW)["stale_recheck_suggested"])

    def test_rename_chain_cannot_be_overridden_by_useful(self):
        signals = {"old/a": rename("mid/a"), "mid/a": rename("new/a")}
        marks = {"old/a": REJECT, "new/a": USEFUL}
        for aliases in (None, {"old/a": "mid/a", "mid/a": "new/a"}):
            for key in ("old/a", "mid/a", "new/a"):
                report = sanity.run_sanity_check(key, marks=marks, signals_map=signals, aliases=aliases)
                self.assertEqual("rejected", report["state"])
                self.assertEqual("old/a", report["exact_match"]["finding"])
                self.assertFalse(report["eligible_positive"])
        cycle = {"old/a": rename("new/a"), "new/a": rename("old/a")}
        self.assertTrue(sanity.is_eligible_positive("new/a", marks=marks, signals_map=cycle))

    def test_non_rename_edges_are_informational_even_with_alias_hint(self):
        for kind in ("trivial_fork", "meaningful_fork", "shadow_clone", "suspected_impersonator"):
            with self.subTest(kind=kind):
                signal = dict(lineage_kind=kind, canonical_repo="up/a", parent_repo="up/a")
                report = sanity.run_sanity_check("up/a", marks={"copy/a": REJECT},
                                                 signals_map={"copy/a": signal}, aliases={"copy/a": "up/a"})
                self.assertIs(report["eligible_positive"], True)
                self.assertEqual("clear", report["state"])
                self.assertEqual([], report["repo_or_child_matches"])
                self.assertEqual([{"finding": "copy/a", "lineage_kind": kind}], report["related_matches"])

    def test_inventory_children_siblings_relations_and_overlaps(self):
        a, b = "org/r::a", "org/r::b"
        subjects = {"org/r": [{"subject_key": a}, {"subject_key": b}]}
        args = dict(marks={a: REJECT, b: USEFUL}, subjects_map=subjects)
        parent = sanity.run_sanity_check("org/r", **args)
        self.assertEqual("warn", parent["state"])
        self.assertTrue(parent["eligible_positive"])
        self.assertEqual([a, b], [row["finding"] for row in parent["repo_or_child_matches"]])
        edges = [dict(source_key=b, target_key="org/x", relation_type="redirects_to", verified=0),
                 dict(source_key="org/y", target_key=b, relation_type="substitutes", verified=1)]
        sibling = sanity.run_sanity_check(b, **args, relations=edges, installs={"overlaps": {"r": {}}})
        self.assertEqual("clear", sibling["state"])
        self.assertEqual({"org/r", "org/x", "org/y", a}, {r["finding"] for r in sibling["related_matches"]})
        self.assertEqual([], sibling["repo_or_child_matches"])

    def test_parent_warning_and_parent_veto(self):
        for mark, signal, state, eligible in (
                (REJECT, {}, "warn", True), ({}, ARCHIVE, "warn", False),
                ({}, LURE, "quarantined", False), ({}, {"caution_flags_json": '["risk"]'}, "warn", True)):
            report = sanity.run_sanity_check("a/b::skill", marks={"a/b": mark, "a/b::skill": USEFUL},
                                             signals_map={"a/b": signal})
            self.assertEqual(state, report["state"])
            self.assertIs(eligible, report["eligible_positive"])
            self.assertEqual("a/b", report["repo_or_child_matches"][0]["finding"])

    def test_sha_only_and_later_rejection_boundary(self):
        meta = dict(head_sha="abcdef1", pushed_at=START, recorded_at="2024-12-31T19:00:00-05:00")
        signal = dict(pushed_at=START, head_sha="abcdef2")
        for sha, expected in (("abcdef1", False), (None, False), ("abcdef2", True)):
            report = sanity.run_sanity_check("a/b", marks={"a/b": REJECT}, verdict_meta={"a/b": meta},
                                             signals_map={"a/b": dict(signal, head_sha=sha)}, now=NOW)
            self.assertIs(expected, report["stale_recheck_suggested"])
            self.assertEqual(90, report["exact_match"]["age_days"])
        later = "2025-01-02T00:00:00"
        for mark, baseline in ((dict(REJECT, last_at=later), meta), (REJECT, dict(meta, recorded_at=later))):
            self.assertFalse(sanity.evaluate_staleness(mark, baseline, signal, now=NOW)[0])

    def test_activity_requires_newer_timestamp_when_provided(self):
        for stamp, expected in ((START, False), ("bad", False), ("2025-01-01T02:00:00+01:00", True)):
            signal = dict(activity_kind="substantive_update", activity_changed_at=stamp)
            self.assertIs(expected, sanity.evaluate_staleness(REJECT, {}, signal, now=NOW)[0])
        self.assertTrue(sanity.evaluate_staleness(REJECT, {}, {"pushed_at": NOW}, now=NOW)[0])
        self.assertFalse(sanity.evaluate_staleness(REJECT, {}, {"pushed_at": NOW}, now=NOW, stale_days=91)[0])

    def test_filter_keeps_counts_and_deduplicates_warnings(self):
        def rows(*names):
            return [{"full_name": name} for name in names]

        parts = dict(exists=rows("New/A", "a/ok"), dead=rows("a/bad", "a/archive"),
                     unchecked=rows("a/lure"), gap={"found": {}},
                     already_ours={"repos": rows("a/archive", "a/lure", "a/bad", "new/a", "a/ok"),
                                   "notes": ["keep"]})
        answer = {"parts": parts}
        signals = {"a/archive": ARCHIVE, "a/lure": LURE, "old/a": rename("new/a"), "new/a": {"pushed_at": NOW}}
        summary = sanity.filter_idea_check_answer(answer, marks={"a/bad": REJECT, "old/a": REJECT},
                                                  signals_map=signals, now=NOW)
        self.assertEqual(["already_ours", "dead", "exists", "gap", "unchecked"], sorted(parts))
        self.assertEqual({"exists": 1, "dead": 1, "unchecked": 0}, parts["gap"]["found"])
        self.assertEqual(rows("a/ok"), parts["exists"])
        self.assertEqual(rows("a/archive"), parts["dead"])
        self.assertEqual({"repos": rows("a/ok"), "notes": ["keep"]}, parts["already_ours"])
        self.assertEqual(4, summary["filtered_count"])
        self.assertEqual(5, summary["checked"])
        self.assertEqual(1, summary["stale_recheck_count"])
        self.assertEqual(4, len(summary["warnings"]))
        self.assertNotIn("sanity", answer)
        self.assertIsNone(sanity.filter_idea_check_answer(answer, marks={}))


    def test_adopted_alternatives_from_studio_fts_and_cosine(self):
        with tempfile.TemporaryDirectory() as folder:
            db = Path(folder) / "index.sqlite"
            with closing(sqlite3.connect(db)) as conn:
                conn.executescript("""
                    CREATE TABLE repos(full_name TEXT PRIMARY KEY, sources TEXT);
                    CREATE VIRTUAL TABLE items_fts USING fts5(kind UNINDEXED, key UNINDEXED, name, body);
                    CREATE TABLE repo_vectors(key TEXT PRIMARY KEY, vector BLOB);
                """)
                for name in ("a/tool", "a/fts", "a/bad", "a/lure", "a/old", "a/alias", "a/archive"):
                    conn.execute("INSERT INTO repos VALUES (?, ?)", (name, '["library"]'))
                    conn.execute("INSERT INTO items_fts VALUES ('repo', ?, ?, 'formatter')", (name, name))
                for name, x in (("a/tool", 1), ("a/vector", 2), ("a/negative", -1), ("a/bad", 1),
                                ("a/unknown", 1), ("a/lure", 1), ("a/archive", 1), ("a/alias", 1)):
                    conn.execute("INSERT INTO repo_vectors VALUES (?, ?)", (name, struct.pack("<ff", x, 0)))
                conn.commit()
            before = db.read_bytes()
            comparisons = [dict(relation="supersedes", target="a/tool", subject="a/new"),
                           dict(relation="supersedes", target="a/negative", subject="a/tool")]
            for winner in ("a/win", "a/bad", "a/lure", "a/archive", "a/alias", "a/unknown"):
                comparisons.append(dict(relation="competes_with", repos=["a/tool", winner], winner=winner))
            report = sanity.run_sanity_check(
                "a/tool", index_db_path=db, comparisons=comparisons,
                marks={"a/new": USEFUL, "a/bad": REJECT, "a/old": REJECT, "a/negative": USEFUL},
                signals_map={"a/lure": LURE, "a/archive": ARCHIVE, "a/old": rename("a/alias")},
                installs={"repos": {"a/vector": {"status": "cloned"}, "a/win": {"status": "installed"}}})
            self.assertEqual({"a/new": "supersedes", "a/win": "competes_with", "a/fts": "fts",
                              "a/vector": "cosine"},
                             {r["finding"]: r["via"] for r in report["adopted_alternatives"]})
            self.assertEqual(before, db.read_bytes())
            missing = db.with_name("missing.sqlite")
            sanity.run_sanity_check("a/tool", index_db_path=missing)
            self.assertFalse(missing.exists())

    def test_hostile_fields_remain_plain_text(self):
        hostile = "\x00\n## Forged\r\n<img> [click](javascript:bad) ![x](bad) \u202e"
        report = sanity.run_sanity_check("a/b", marks={"a/b": dict(REJECT, note=hostile)})
        report["related_matches"].append(dict(finding="x/y", title=hostile, description=hostile))
        for value in (report, {"warnings": [report]}):
            text = sanity.render_sanity_markdown(value)
            self.assertEqual(["## Prior rejections & sanity warnings"],
                             [line for line in text.splitlines() if line.startswith("#")])
            self.assertEqual(3, text.count("Forged"))
            for token in ("## Forged", "<", ">", "](", "\x00", "\r", "\u202e"):
                self.assertNotIn(token, text)


if __name__ == "__main__":
    unittest.main()
