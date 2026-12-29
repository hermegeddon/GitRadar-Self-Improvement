"""Offline repository-tree discovery, display metadata and lineage hints."""

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
try:
    import gitradar_subjects as subjects
    from gitradar_signals_core import canonical_subject_key
finally:
    sys.path.pop(0)


def discover(*paths, **kwargs):
    return subjects.discover_tree_subjects("Org/Pack", list(paths), **kwargs)


class DiscoveryTests(unittest.TestCase):
    def test_single_artifacts_keep_repository_identity(self):
        for paths in [
            [], ["plugin.json"], ["SKILL.md", ".claude/skills/same/SKILL.md"],
            ["skills/a/SKILL.md", ".codex/skills/A/SKILL.md", "skills/a/plugin.json"],
            [".claude-plugin/plugin.json", ".agents/plugins/marketplace.json"],
            ["skills/a/SKILL.md", "examples/b/SKILL.md", "archived/c/plugin.yaml"],
        ]:
            with self.subTest(paths=paths):
                self.assertEqual(discover(*paths), [])

    def test_root_counts_but_never_mints_a_dot_key(self):
        rows = discover("SKILL.md", "skills/other/SKILL.md")
        self.assertEqual([row["subject_key"] for row in rows], ["org/pack::skills/other"])

    def test_exclusions_cannot_push_a_repo_over_threshold(self):
        for segment in ("node_modules", "vendor", "third_party", "fixture", "fixtures",
                        "test", "tests", "testdata", "bench", "benchmarks", "__pycache__", ".git"):
            with self.subTest(segment=segment):
                self.assertEqual(discover("a/SKILL.md", f"src/{segment}/b/plugin.json"), [])
        for segment in ("example", "examples", "deprecated", "archive", "archived",
                        "dist", "build", "localized"):
            path = f"{segment}/b/SKILL.md"
            self.assertEqual(discover("a/SKILL.md", path), [])
            self.assertEqual(discover("a/SKILL.md", "c/SKILL.md", path)[-1]["penalty"], 200 + len(path))

    def test_invalid_paths_and_noncanonical_manifest_names(self):
        for subdir in ("", ".", "..", "../foo", "a/../b", "a/./b", "/bad", "a//b",
                       "a\\b", "a/b:c", " bad", "bad ", "bad\npath", "x" * 161, "İ" * 81):
            with self.subTest(subdir=subdir):
                self.assertIsNone(subjects.safe_subject_key_from_path("org/pack", subdir))
                self.assertEqual(discover("good/SKILL.md", subdir + "/SKILL.md"), [])
        self.assertIsNone(subjects.safe_subject_key_from_path("org/pack::child", "nested"))
        self.assertEqual(discover("good/SKILL.md", "b/skill.md", "c/Plugin.json",
                                  "d/marketplace.json", "e/NOTSKILL.md", "f/plugin.yml"), [])
        self.assertEqual(len(discover("good/SKILL.md", "x" * 160 + "/SKILL.md")), 2)

    def test_mirrors_and_same_directory_have_one_deterministic_winner(self):
        paths = ["skills/Alpha/SKILL.md", "skills/Alpha/plugin.json", "examples/alpha/SKILL.md",
                 ".claude/skills/alpha/SKILL.md", ".claude/skills/bar/SKILL.md",
                 "longer-path/Alpha/SKILL.md", "ztools/alpha/SKILL.md"]
        rows = discover(*paths)
        self.assertEqual(rows, discover(*reversed(paths)))
        self.assertEqual(rows[0], dict(subject_key="org/pack::skills/alpha", repo_norm="org/pack",
                                      subdir="skills/Alpha", kind="skill", manifest_path=paths[0],
                                      leaf_slug="alpha", penalty=len(paths[0])))
        self.assertEqual(rows[1]["subject_key"], "org/pack::.claude/skills/bar")
        self.assertEqual(rows[1]["penalty"], 100 + len(paths[4]))
        self.assertEqual(subjects.fetch_subject_paths_for_repo(rows[::-1]), [paths[0], paths[4]])

    def test_plugin_and_marketplace_metadata_belong_to_containing_artifacts(self):
        rows = discover("a/.claude-plugin/plugin.json", "b/.claude-plugin/plugin.json",
                        "c/.agents/plugins/marketplace.json", "d/plugin.json", "e/plugin.yaml")
        self.assertEqual({r["subject_key"]: r["kind"] for r in rows},
                         {"org/pack::" + s: "marketplace" if s == "c" else "plugin" for s in "abcde"})

    def test_cap_and_sort_after_deduplication(self):
        paths = [f"skills/s{i:02}/SKILL.md" for i in reversed(range(50))]
        rows = discover(*paths)
        self.assertEqual([r["leaf_slug"] for r in rows], [f"s{i:02}" for i in range(40)])
        self.assertTrue(all(canonical_subject_key(r["subject_key"]) == r["subject_key"] for r in rows))
        for limit in (-1, 0, 1, 80):
            self.assertEqual(discover(*paths, max_subjects=limit), rows[:max(0, limit)])


def parse(text, manifest="SKILL.md"):
    rows = discover("skills/alpha/" + manifest, "other/SKILL.md")
    stub = next(row for row in rows if row["leaf_slug"] == "alpha")
    return subjects.parse_subject_manifest(stub, text)


class ManifestTests(unittest.TestCase):
    def test_front_matter_only_and_yaml_block_styles(self):
        for style in (">", "|", ">-", "|+"):
            text = (f"\ufeff---\r\nname: 'Alpha''s tool'\r\ndescription: {style}\r\n"
                    "  Works on\n  <b>café</b> files.\n---\nname: Ignore me")
            row = parse(text)
            self.assertEqual(row["name"], "Alpha's tool")
            self.assertEqual(row["description"], "Works on café files.")
            self.assertEqual(row["body_bytes"], len(text.encode()))
        row = parse('name: "Example"\ndescription: \'Fast  tool\'\nother:\n  name: nested', "plugin.yaml")
        self.assertEqual((row["name"], row["description"]), ("Example", "Fast tool"))

    def test_json_metadata_is_inert_bounded_text(self):
        for manifest in ("plugin.json", ".claude-plugin/plugin.json", ".agents/plugins/marketplace.json"):
            text = "\ufeff" + json.dumps({"name": "<b>Alpha</b>\x07\u202e Beta",
                                          "description": "<i>A</i>\t\n" + "x" * 300})
            row = parse(text, manifest)
            self.assertEqual(row["name"], "Alpha Beta")
            self.assertEqual(row["description"], "A " + "x" * 238)
        self.assertEqual(parse("name: " + "a" * 150)["name"], "a" * 120)

    def test_malformed_binary_and_wrong_type_fallback(self):
        for raw in ("{", "[]", '{"name": 42, "description": []}', "[" * 2000 + "]" * 2000):
            row = parse(raw, "plugin.json")
            self.assertEqual((row["name"], row["description"]), ("alpha", ""))
        row = parse("name: unsafe\n\x00moved to org/pack::bad")
        self.assertEqual((row["name"], row["description"], row["relations"]), ("alpha", "", []))

    def test_limit_counts_bytes_and_drops_partial_targets(self):
        tail = "\nmoved to org/pack::short"
        text = "é" * ((65536 - len(tail)) // 2) + tail + "longer\nname: late"
        row = parse(text)
        self.assertEqual(row["body_bytes"], len(text.encode()))
        self.assertEqual(row["relations"], [])
        self.assertEqual(row["name"], "alpha")
        self.assertEqual(parse("name: first\n" + "x" * 65536)["name"], "first")


class PointerTests(unittest.TestCase):
    def test_phrases_and_directions(self):
        for relation, phrases in [
            ("redirects_to", ["moved to", "redirects to", "superseded by", "replaced by", "mirror of"]),
            ("substitutes", ["copied from", "adapted from", "fork of", "substitute for"]),
        ]:
            for phrase in phrases:
                with self.subTest(phrase=phrase):
                    rows = parse(f"{phrase.upper()} Org/New::Skills/Beta.")["relations"]
                    self.assertEqual(rows, [dict(source_key="org/pack::skills/alpha",
                                                 target_key="org/new::skills/beta", relation_type=relation,
                                                 provenance="detected_pointer", verified=0, note=phrase)])

    def test_urls_markdown_and_duplicate_evidence(self):
        text = ("Moved to [tool](https://github.com/Org/New/tree/main/Skills/Beta#readme).\n"
                "Redirects to github.com/org/new/blob/main/skills/beta/SKILL.md\n"
                "Copied from https://skills.sh/Org/New/Gamma\n"
                "Adapted from https://github.com/Other/Repo.")
        self.assertEqual([r["target_key"] for r in parse(text)["relations"]],
                         ["org/new::skills/beta", "org/new::gamma", "other/repo"])
        data = json.dumps({"description": "Moved to org/new::tool", "verified": 1})
        self.assertEqual(parse(data, "plugin.json")["relations"][0]["verified"], 0)

    def test_negations_self_edges_and_invalid_targets(self):
        for phrase in ("not a fork of", "not copied from", "nor a mirror of", "unlike a fork of",
                       "never adapted from", "isn't a substitute for"):
            self.assertEqual(parse(phrase + " org/new::alpha")["relations"], [])
        for target in ("Org/Pack::Skills/Alpha", "https://github.com/org/pack/tree/main/skills/alpha",
                       "org/new::../bad", "org/new::x:y", "org/new::bad\\path",
                       "org/new::" + "x" * 161, "github.com/org/new/issues/2",
                       "https://github.com/org/new/tree/main/%2e%2e/bad",
                       "https://github.com/org/new/tree/main/foo%2fbar",
                       "https://github.com/org/new/tree/main/%3cb%3e",
                       "https://github.com.invalid/org/new", "skills.sh/org/new/bad/extra"):
            with self.subTest(target=target):
                self.assertEqual(parse("Moved to " + target)["relations"], [])


if __name__ == "__main__":
    unittest.main()
