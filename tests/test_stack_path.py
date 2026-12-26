"""Offline checks for stack overrides and settings shared with Studio."""
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import runpy
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
SCORE = SCRIPTS / "gitradar-score.py"
DISCOVER = SCRIPTS / "gitradar-discover.py"
INVALID_STACKS = (
    None, "{", "[]", '{"languages": []}', '{"frameworks": {"x": "1"}}',
    '{"license_preferences": {"x": true}}', '{"languages": {"x": NaN}}',
    '{"frameworks": {"x": Infinity}}', '{"topic_bonus": -Infinity}',
    '{"topic_bonus": false}', '{"ecosystem_keywords": "text"}',
    '{"noise_description_keywords": [1]}',
)


def load_script(path, *args):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    with patch.object(sys, "argv", [str(path), *args]):
        spec.loader.exec_module(module)
    return module


class StackCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.stack = self.root / "preferences.json"
        self.settings = self.root / "settings.json"

    def write_settings(self, **sections):
        self.settings.write_text(json.dumps(sections), encoding="utf-8")
        return str(self.settings)

    def invalid_stacks(self):
        for content in INVALID_STACKS:
            if content is None:
                self.stack.unlink(missing_ok=True)
            else:
                self.stack.write_text(content, encoding="utf-8")
            yield content


class StackLoaderTests(StackCase):
    def setUp(self):
        super().setUp()
        self.score = load_script(SCORE)

    def test_only_the_implicit_file_can_fall_back(self):
        with patch.object(self.score, "STACK_FILE", self.stack):
            for content in self.invalid_stacks():
                with self.subTest(content=content):
                    self.assertEqual(self.score.load_stack()["languages"]["python"], 30)
                    with self.assertRaises((OSError, ValueError)):
                        self.score.load_stack(strict=True)
                    with self.assertRaises((OSError, ValueError)):
                        self.score.load_stack(self.stack)
            self.stack.write_text('{"topic_bonus": 1}', encoding="utf-8")
            self.assertEqual(self.score.load_stack()["topic_bonus"], 1)

    def test_unknown_keys_are_rejected_only_for_strict_or_explicit_stacks(self):
        self.stack.write_text('{"language": {"sample": 2}, "topic_bonus": 1}', encoding="utf-8")
        with patch.object(self.score, "STACK_FILE", self.stack):
            self.assertEqual(self.score.load_stack()["topic_bonus"], 1)
            with self.assertRaisesRegex(ValueError, "unknown stack key: language"):
                self.score.load_stack(strict=True)
            with self.assertRaisesRegex(ValueError, "unknown stack key: language"):
                self.score.load_stack(self.stack)

    def test_unreadable_file_and_bad_utf8(self):
        with self.assertRaises(OSError):
            self.score.load_stack(self.root)
        self.stack.write_bytes(b"\xff")
        with self.assertRaises(ValueError):
            self.score.load_stack(self.stack)

    def test_merge_weight_maps_and_replace_lists(self):
        self.stack.write_text(json.dumps({
            "name": "synthetic", "description": "sample", "languages": {"python": 1.5, "sample": 2},
            "ecosystem_keywords": ["sample"], "noise_description_keywords": [],
        }), encoding="utf-8")
        result = self.score.load_stack(self.stack)
        self.assertEqual(result["languages"]["python"], 1.5)
        self.assertEqual(result["languages"]["sample"], 2)
        self.assertEqual(result["languages"]["rust"], 25)
        self.assertEqual(result["ecosystem_keywords"], ["sample"])
        self.assertEqual(result["noise_description_keywords"], [])

    def test_cli_uses_override_and_refuses_bad_stack_before_input(self):
        source = self.root / "input.json"
        output = self.root / "result.json"
        command = [sys.executable, str(SCORE), "--stack", str(self.stack),
                   "--input", str(source), "--output", str(output)]
        for content in self.invalid_stacks():
            with self.subTest(content=content):
                result = subprocess.run(command, capture_output=True, text=True)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn(self.stack.name, result.stderr)
                self.assertNotIn("Traceback", result.stderr)
                self.assertFalse(output.exists())

        source.write_text('{"repos": [{"language": "Sample"}]}', encoding="utf-8")
        self.stack.write_text('{"languages": {"sample": 2}}', encoding="utf-8")
        result = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(output.read_text(encoding="utf-8"))["repos"][0]["score"], 2)


@unittest.skipUnless(importlib.util.find_spec("fcntl"), "discovery and Studio require fcntl")
class RadarStackTests(StackCase):
    def test_settings_relative_paths_and_install_roots(self):
        radar = load_script(DISCOVER)
        roots = [{"path": "a/../tools", "kind": "installed"}, {"path": "~/sources", "kind": "cloned"}]
        path = self.write_settings(scoring={"stack_path": self.stack.name},
                                   signals={"db_path": "/mnt/c/example/repo-signals.sqlite"},
                                   local_installs={"roots": roots, "cache_path": "cache.json",
                                                   "external_manifest_path": "~/manifest.json"})
        values = radar.load_settings(path)
        self.assertEqual(values["scoring.stack_path"], str(self.stack))
        self.assertIsNone(radar.STACK_PATH)
        self.assertIsNone(radar.SETTINGS["scoring.stack_path"])
        self.assertEqual(values["signals.db_path"], "/mnt/c/example/repo-signals.sqlite")
        self.assertEqual(values["local_installs.cache_path"], str(self.root / "cache.json"))
        self.assertEqual(values["local_installs.external_manifest_path"], str(Path.home() / "manifest.json"))
        self.assertEqual(values["local_installs.roots"], [
            {"path": str(self.root / "tools"), "kind": "installed"},
            {"path": str(Path.home() / "sources"), "kind": "cloned"},
        ])

    def test_optional_paths(self):
        radar = load_script(DISCOVER)
        for key in ("scoring.stack_path", "signals.db_path", "local_installs.cache_path",
                    "local_installs.external_manifest_path"):
            for empty in (None, ""):
                self.assertIsNone(radar.load_settings(self.write_settings(**{key: empty}))[key])
            for invalid in (False, 0, " ", []):
                with self.assertRaises(radar.SettingsError):
                    radar.load_settings(self.write_settings(**{key: invalid}))

    def test_install_root_schema(self):
        radar = load_script(DISCOVER)
        for root in ("folder", {}, {"kind": "installed", "path": " "}, {"path": "folder"},
                     {"path": "folder", "kind": "other"}, {"path": "folder", "kind": "cloned", "extra": 1}):
            with self.subTest(root=root), self.assertRaises(radar.SettingsError):
                radar.load_settings(self.write_settings(local_installs={"roots": [root]}))

    def test_integer_bounds_and_defaults(self):
        radar = load_script(DISCOVER)
        for key, minimum, maximum, default in (
            ("signals.daily_top", 0, 500, 60), ("signals.library_cap", 0, 500, 40),
            ("signals.queue_cap", 0, 500, 40),
            ("signals.vitality_window_days", 30, 3650, 400), ("signals.vitality_max_pages", 1, 50, 5),
            ("signals.stale_after_days", 1, 365, 21), ("local_installs.ttl_seconds", 60, 86400, 900),
            ("local_installs.max_depth", 0, 3, 3),
        ):
            self.assertEqual(radar.SETTINGS[key], default)
            for value in (minimum, maximum):
                self.assertEqual(radar.load_settings(self.write_settings(**{key: value}))[key], value)
            for value in (minimum - 1, maximum + 1, True, float(minimum)):
                with self.subTest(key=key, value=value), self.assertRaises(radar.SettingsError):
                    radar.load_settings(self.write_settings(**{key: value}))

    def test_copied_example_uses_bundled_stack(self):
        example = SCRIPTS.parent / "config" / "settings.example.json"
        self.settings.write_bytes(example.read_bytes())
        radar = load_script(DISCOVER, "--settings", str(self.settings))
        self.assertIsNone(radar.STACK_PATH)
        self.assertEqual(radar.score_all([{"language": "Python"}])[0]["score"], 30)

    def test_keywords_bypass_missing_override(self):
        path = self.write_settings(scoring={"engine": "keywords", "stack_path": "missing.json"})
        radar = load_script(DISCOVER, "--settings", path)
        with patch.object(radar, "_load_score_module", side_effect=AssertionError("loaded stack")):
            self.assertEqual(radar.score_all([]), [])

    def test_discovery_refuses_override_before_collection_or_fallback(self):
        path = self.write_settings(scoring={"stack_path": self.stack.name},
                                   paths={"data_dir": "state", "output_dir": "reports"})
        for content in self.invalid_stacks():
            with self.subTest(content=content):
                stderr = io.StringIO()
                with (patch.object(sys, "argv", [str(DISCOVER), "--settings", path]),
                      patch("urllib.request.urlopen") as request, patch("subprocess.Popen") as process,
                      contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit) as refused):
                    runpy.run_path(str(DISCOVER), run_name="__main__")
                self.assertEqual(refused.exception.code, 2)
                self.assertIn("scoring.stack_path", stderr.getvalue())
                self.assertNotIn("CONFIG:", stderr.getvalue())
                self.assertNotIn("builtin keywords", stderr.getvalue())
                request.assert_not_called()
                process.assert_not_called()
                self.assertFalse((self.root / "state").exists())

    def test_scoring_rechecks_the_file_and_never_substitutes_keywords(self):
        self.stack.write_text('{"languages": {"sample": 2}}', encoding="utf-8")
        path = self.write_settings(scoring={"stack_path": self.stack.name})
        radar = load_script(DISCOVER, "--settings", path)
        self.assertEqual(radar.STACK_PATH, str(self.stack))
        row = radar.score_all([{"language": "sample"}])[0]
        self.assertEqual((row["score"], row["score_source"]), (2, "config/stack.json"))
        self.stack.unlink()
        with self.assertRaises(radar.SettingsError):
            radar.score_all([{}])
        with patch.object(radar, "_load_score_module", return_value=None), self.assertRaises(radar.SettingsError):
            radar.score_all([{}])

    def test_studio_uses_daily_settings_and_requires_reproducible_weights(self):
        studio = load_script(SCRIPTS / "gitradar-studio.py")
        self.stack.write_text('{"languages": {"sample": 40}}', encoding="utf-8")
        path = self.write_settings(scoring={"stack_path": self.stack.name})
        (self.root / "own.json").write_text("{}", encoding="utf-8")
        radar = load_script(DISCOVER)
        radar.DATA_DIR = str(self.root)
        radar.SETTINGS.update({"studio.radar_settings_path": path, "scoring.stack_path": str(self.root / "own.json")})

        day = "2026-12-10"
        when = day + "T12:00:00Z"
        repo = dict(full_name="org/sample", stars=0, language="Sample", topics=["react-native"],
                    created_at=when, license="MIT", description="Tool", score_source="config/stack.json",
                    score=100.0, classification="ADOPT")
        source = self.root / "discoveries-daily.json"
        source.write_text(json.dumps(dict(mode="daily", collected_at=when, repos=[repo])), encoding="utf-8")
        listing = self.root / "gitradar-repos-daily.txt"
        listing.write_text("[REPO] org/sample | score:100.0 | classification:ADOPT\n", encoding="utf-8")
        manifest = dict(mode="daily", status="complete", date=day, collected_at=when, repos_listed=1,
                        repos_found=1, repos_text=listing.name, discoveries_sha256=hashlib.sha256(source.read_bytes()).hexdigest(),
                        repos_text_sha256=hashlib.sha256(listing.read_bytes()).hexdigest())
        (self.root / "gitradar-manifest-daily.json").write_text(json.dumps(manifest), encoding="utf-8")

        def project():
            return studio.projected_scores(radar, self.root, "gitradar", day)

        self.assertEqual(project()[0]["score"], 93.33)
        self.stack.write_text("{}", encoding="utf-8")
        self.assertIsNone(project())
        self.stack.unlink()
        self.assertIsNone(project())
        radar.SETTINGS["scoring.stack_path"] = str(self.stack)
        self.write_settings(scoring={})
        self.stack.write_text('{"languages": {"sample": 40}}', encoding="utf-8")
        self.assertEqual(project()[0]["original_score"], 100)
