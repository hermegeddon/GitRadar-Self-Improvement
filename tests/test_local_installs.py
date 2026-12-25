"""Portable contract tests for the local inventory and CLI."""

import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
SPEC = importlib.util.spec_from_file_location("gitradar_local_installs", SCRIPTS / "gitradar_local_installs.py")
scanner = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(scanner)
NOW = datetime(2026, 1, 2, 3, 4, tzinfo=timezone.utc)
MISSING_CACHE = {"repos": {}, "overlaps": {}, "stale": True, "missing": True}


class RemoteUrlTests(unittest.TestCase):
    def test_import_preserves_argv_and_does_not_import_posix_locking(self):
        import builtins

        real_import = builtins.__import__
        before = sys.argv
        arguments = sys.argv.copy()

        def import_without_fcntl(name, *args, **kwargs):
            if name == "fcntl":
                self.fail("The scanner imported fcntl.")
            return real_import(name, *args, **kwargs)

        with patch.object(builtins, "__import__", import_without_fcntl):
            SPEC.loader.exec_module(importlib.util.module_from_spec(SPEC))
        self.assertIs(sys.argv, before)
        self.assertEqual(sys.argv, arguments)

    def test_exact_urls_are_canonical_and_drop_credentials(self):
        expected = {"repo_norm": "sample-org/project.name_2", "exact": True}
        for url in (
            "https://GitHub.COM/Sample-Org/Project.Name_2.git/",
            "https://account:dummy-secret-value@github.com/Sample-Org/Project.Name_2",
            "ssh://git@github.com/Sample-Org/Project.Name_2.git",
            "ssh://git@ssh.github.com:443/Sample-Org/Project.Name_2.git",
            "git@github.com:Sample-Org/Project.Name_2.git",
        ):
            with self.subTest(url=url):
                self.assertEqual(scanner.normalize_github_repo_url(url), expected)

    def test_ssh_aliases_offer_only_bare_names(self):
        expected = {"repo_norm": None, "bare_name": "example-plugin", "exact": False}
        for url in (
            "git@custom-alias:Sample-Org/Example-Plugin.git",
            "ssh://git@custom-alias/Sample-Org/Example-Plugin.git/",
            "git@github.com-work:Sample-Org/Example-Plugin.git",
            "git@work-github.com:Sample-Org/Example-Plugin.git",
            "gh-work:Sample-Org/Example-Plugin.git",
        ):
            self.assertEqual(scanner.normalize_github_repo_url(url), expected)

    def test_lookalike_hosts_and_invalid_repo_paths_are_rejected(self):
        invalid = (
            "https://evilgithub.com/sample/example",
            "https://github.com.evil.tld/sample/example",
            "git@not-github.com:sample/example.git",
            "ssh://git@github.com.evil.tld/sample/example",
            "git@evilgithub.com:sample/example.git",
            "git@github.com-work.evil.tld:sample/example.git",
            "https://work-github.com/sample/example",
            "https://ssh.github.com/sample/example",
            "https://github.com@sample.invalid/sample/example",
            "https://github.com/sample/example/tree/main",
            "https://github.com/sample/%2e%2e",
            "https://github.com/sample/..",
            "https://github.com/with_underscore/example",
            "https://github.com/sample/exam\tple",
            "D:\\sample\\example",
            "D:/sample/example",
            "D:sample/example",
            "sample/example",
            None,
        )
        for url in invalid:
            with self.subTest(url=url):
                self.assertIsNone(scanner.normalize_github_repo_url(url))


class LocalInventoryTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def write(self, path, text):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def git_repo(self, directory, url):
        self.write(directory / ".git" / "config", f'[remote "origin"]\n    url = {url}\n')
        return directory

    def snapshot(self, *roots, **kwargs):
        return scanner.scan_local_installs(
            [{"path": path, "kind": kind} for path, kind in roots], now=NOW, **kwargs
        )

    def directory_link(self, path, target):
        try:
            path.symlink_to(target, target_is_directory=True)
        except OSError:
            if os.name != "nt":
                raise
            import _winapi
            _winapi.CreateJunction(str(target), str(path))

    def test_only_origin_and_upstream_urls_are_read(self):
        repo = self.directory / "checkout"
        self.write(repo / "ignored.cfg", '[remote "origin"]\nurl = https://github.com/sample/included\n')
        self.write(repo / ".git" / "config", "\n".join((
            '[include]', 'path = ../ignored.cfg',
            '[includeIf "gitdir:**"]', 'path = ../ignored.cfg',
            '[remote "Origin"]', 'url = https://github.com/sample/case-mismatch',
            '[remote "fork"]', 'url = https://github.com/sample/ignored',
            '[remote "origin"]', 'pushurl = https://github.com/sample/write-only',
            'unrelated = continued \\', 'url = https://github.com/sample/continuation',
            'uRL = "https://github.com/Sample/Primary.git" # primary',
            '[REMOTE "upstream"]', 'url = ssh://git@github.com/sample/secondary',
        )))

        cache = self.snapshot((self.directory, "cloned"))
        self.assertEqual(set(cache["repos"]), {"sample/primary", "sample/secondary"})
        self.assertEqual(scanner.match_repo_install_status(cache, "sample/primary"),
                         {"status": "cloned", "source_kind": "git_remote"})

    def test_linked_worktrees_count_shared_config_once(self):
        primary = self.git_repo(self.directory / "primary", "https://github.com/sample/shared")
        for name in ("linked-one", "linked-two"):
            private_dir = primary / ".git" / "worktrees" / name
            self.write(private_dir / "commondir", "../..\n")
            self.write(self.directory / name / ".git", f"gitdir: ../primary/.git/worktrees/{name}\n")
            self.write(private_dir / "config", '[remote "origin"]\nurl = https://github.com/sample/shadow\n')

        cache = self.snapshot((self.directory, "cloned"))
        self.assertEqual(cache["repos"], {
            "sample/shared": {"status": "cloned", "source_kind": "git_remote", "count": 1},
        })

    def test_linux_translates_windows_drive_gitdir_and_commondir(self):
        mounts = self.directory / "mnt"
        checkout = self.directory / "checkout"
        self.write(checkout / ".git", "gitdir: Q:\\project\\worktrees\\checkout\n")
        self.write(mounts / "q/project/worktrees/checkout/commondir", "Q:/project/shared\n")
        self.write(mounts / "q/project/shared/config", '[remote "origin"]\nurl = git@github.com:sample/translated\n')

        with patch.object(scanner.sys, "platform", "linux"), patch.object(scanner, "_WSL_MOUNTS", mounts):
            cache = self.snapshot((checkout, "cloned"))
            self.assertIn("sample/translated", cache["repos"])
            self.assertIsNone(scanner._git_path(checkout, "Q:/missing"))
        self.assertNotIn(str(mounts), json.dumps(cache))

    def test_scan_depth_and_prunes_repos_and_heavy_directories(self):
        self.git_repo(self.directory / "a/b/allowed", "https://github.com/sample/allowed")
        self.git_repo(self.directory / "a/b/c/deep", "https://github.com/sample/deep")
        self.git_repo(self.directory / "outer", "https://github.com/sample/outer")
        self.git_repo(self.directory / "outer/inner", "https://github.com/sample/inner")
        for folder in ("node_modules", ".venv", "venv", "__pycache__", ".tox", "target", "dist", "build"):
            self.git_repo(self.directory / folder / "buried", "https://github.com/sample/pruned")
        for depth in (3, 8):
            cache = self.snapshot((self.directory, "cloned"), max_depth=depth)
            self.assertEqual(set(cache["repos"]), {"sample/allowed", "sample/outer"})
        cache = self.snapshot((self.directory, "cloned"), max_depth=1)
        self.assertEqual(set(cache["repos"]), {"sample/outer"})

    def test_links_are_followed_only_for_installed_top_level_entries(self):
        installed = self.directory / "inventory"
        skills = installed / "skills"
        skills.mkdir(parents=True)
        deployed = self.git_repo(self.directory / "deployed", "https://github.com/sample/deployed")
        elsewhere = self.git_repo(self.directory / "elsewhere", "https://github.com/sample/elsewhere")
        self.directory_link(skills / "linked-one", deployed)
        self.directory_link(skills / "linked-two", deployed)
        self.directory_link(installed / "loop-back", installed)
        nested = installed / "nested"
        nested.mkdir()
        self.directory_link(nested / "forbidden", elsewhere)
        cloned = self.directory / "clone-root"
        cloned.mkdir()
        self.directory_link(cloned / "forbidden", elsewhere)

        cache = self.snapshot((installed, "installed"), (cloned, "cloned"))
        self.assertEqual(cache["repos"], {
            "sample/deployed": {"status": "installed", "source_kind": "git_remote", "count": 1},
        })
        self.assertNotIn("loop-back", cache["overlaps"])
        self.assertNotIn("forbidden", cache["overlaps"])

    def test_linked_configured_roots_are_scanned(self):
        target = self.directory / "checkout-root"
        self.git_repo(target / "checkout", "https://github.com/sample/linked-root")
        linked = self.directory / "linked-root"
        self.directory_link(linked, target)

        for kind in ("cloned", "installed"):
            with self.subTest(kind=kind):
                cache = self.snapshot((linked, kind))
                self.assertEqual(cache["stats"]["roots_scanned"], 1)
                self.assertEqual(cache["repos"]["sample/linked-root"]["status"], kind)

    def test_linked_installed_containers_allow_entry_links_and_deduplicate(self):
        installed = self.directory / "inventory"
        installed.mkdir()
        target = installed / "deployed-entries"
        target.mkdir()
        deployed = self.git_repo(self.directory / "checkout", "https://github.com/sample/container-link")
        self.directory_link(target / "entry", deployed)
        self.directory_link(target / "loop-back", installed)
        self.directory_link(installed / "skills", target)
        self.directory_link(installed / "plugins", target)

        cache = self.snapshot((installed, "installed"))
        self.assertEqual(cache["repos"], {
            "sample/container-link": {"status": "installed", "source_kind": "git_remote", "count": 1},
        })
        self.assertNotIn("loop-back", cache["overlaps"])

    def test_json_and_yaml_install_metadata(self):
        inventory = self.directory / "inventory"
        self.write(inventory / "plugins/one/plugin.yaml", (
            'description: |\n'
            '  repo: sample/not-metadata\n'
            'repository:\n'
            '  url: "https://github.com/Sample/First.git" # exact\n'
        ))
        self.write(inventory / "plugins/two/plugin.json", json.dumps({
            "repo": "Sample/Second",
            "description": "https://github.com/sample/ignored",
        }))
        self.write(inventory / "plugins/alias/plugin.json", '{"repo":"git@custom-alias:sample/alias-plugin"}')
        self.write(inventory / ".skills-manager.lock", json.dumps({
            "skills": {"one": {"source": "https://github.com/sample/locked"}},
            "path": str(self.directory / "sensitive-location"),
        }))
        self.write(inventory / "skills/third/.skills-manager.lock", (
            "source:\n  repo: sample/third\n"
        ))
        self.write(inventory / "skills/loose-item/SKILL.md", "# Loose skill\n")

        cache = self.snapshot((inventory, "installed"))
        self.assertEqual(set(cache["repos"]), {"sample/first", "sample/second", "sample/locked", "sample/third"})
        self.assertEqual(cache["repos"]["sample/locked"]["source_kind"], "skills_manager")
        self.assertEqual(scanner.match_repo_install_status(cache, "sample/loose-item")["status"],
                         "possible_overlap")
        self.assertEqual(scanner.match_repo_install_status(cache, "sample/alias-plugin"),
                         {"status": "possible_overlap", "source_kind": "plugin_manifest"})
        self.assertNotIn("sensitive-location", json.dumps(cache))

    def test_plugin_metadata_only_accepts_declared_repository_fields(self):
        inventory = self.directory / "inventory"
        self.write(inventory / "json-plugin/plugin.json", '{"repo":"a/mine","dependencies":[{"repo":"b/dep"}]}')
        self.write(inventory / "json-object/plugin.json", json.dumps({
            "repository": {"url": "https://github.com/sample/json-object"},
            "devDependencies": {"source": "https://github.com/sample/json-dev"},
            "author": {"repo": "sample/json-author"},
        }))
        self.write(inventory / "yaml-plugin/plugin.yaml", (
            'repository:\n'
            '  url: https://github.com/sample/yaml-plugin\n'
            '  nested:\n'
            '    url: https://github.com/sample/yaml-nested\n'
            'peerDependencies:\n'
            '  - repo: sample/yaml-peer\n'
            'requires:\n'
            '  repo: sample/yaml-requires\n'
            'homepage: https://github.com/sample/yaml-homepage\n'
            'docs:\n'
            '  repository:\n'
            '    url: https://github.com/sample/yaml-docs\n'
        ))

        cache = self.snapshot((inventory, "installed"))
        self.assertEqual(set(cache["repos"]), {"a/mine", "sample/json-object", "sample/yaml-plugin"})
        self.assertIsNone(scanner.match_repo_install_status(cache, "b/dep")["status"])

    def test_skills_lock_metadata_is_scoped_to_skill_entries(self):
        inventory = self.directory / "inventory"
        self.write(inventory / ".skills-manager.lock", json.dumps({
            "repo": "sample/lock-root",
            "skills": [{
                "source": {"repo": "sample/locked"},
                "dependencies": [{"repo": "sample/dependency"}],
            }],
            "docs": {"repo": "sample/lock-docs"},
        }))
        self.write(inventory / "skills/first/.skills-manager.lock", (
            'repo: sample/yaml-root\n'
            'skills:\n'
            '  first:\n'
            '    source:\n'
            '      repo: sample/yaml-locked\n'
            '    dependencies:\n'
            '      repo: sample/yaml-dependency\n'
        ))
        self.write(inventory / "skills/second/.skills-manager.lock", (
            'skills:\n'
            '  - repository:\n'
            '      url: https://github.com/sample/yaml-list\n'
            '    requires:\n'
            '      repo: sample/yaml-requirement\n'
        ))

        cache = self.snapshot((inventory, "installed"))
        self.assertEqual(set(cache["repos"]), {"sample/locked", "sample/yaml-locked", "sample/yaml-list"})

    def test_install_status_priority_counts_and_privacy(self):
        clones = self.directory / "cloned"
        installs = self.directory / "installed"
        self.git_repo(clones / "private-checkout", "https://account:dummy-secret-value@github.com/sample/shared")
        self.git_repo(clones / "shared-alias", "git@custom-alias:sample/shared")
        self.git_repo(clones / "other", "git@custom-alias:sample/aliased-tool")
        self.git_repo(clones / "overlap", "git@custom-alias:sample/clone-only")
        self.git_repo(clones / "exact", "https://github.com/sample/clone-only")
        self.write(installs / "entry/plugin.json", '{"url":"https://github.com/sample/shared"}')

        cache = self.snapshot((clones, "cloned"), (installs, "installed"))
        self.assertEqual(cache["repos"]["sample/shared"], {
            "status": "installed", "count": 2, "source_kind": "plugin_manifest",
        })
        for repo, status in (
            ("sample/shared", "installed"),
            ("sample/clone-only", "cloned"),
            ("different/shared", "possible_overlap"),
            ("sample/aliased-tool", "possible_overlap"),
            ("sample/unseen", None),
        ):
            self.assertEqual(scanner.match_repo_install_status(cache, repo)["status"], status)

        output = json.dumps(cache)
        for secret in (
            json.dumps(str(self.directory))[1:-1], self.directory.as_posix(),
            "dummy-secret-value", "custom-alias", "private-checkout", "https://",
        ):
            self.assertNotIn(secret, output)
        self.assertTrue(all(type(value) is int for value in cache["stats"].values()))

    def test_generic_names_and_short_names_never_overlap(self):
        for name in (
            "skills", "plugins", "docs", "cli", "tools", "scripts", "app", "core", "src",
            "lib", "test", "tests", "main", "data", "config", "web", "server", "client",
            "agent", "agents", "xyz", "Periscope",
        ):
            (self.directory / name).mkdir()
        self.git_repo(self.directory / "alias", "git@custom-alias:sample/TOOLS")
        cache = self.snapshot((self.directory, "installed"))
        self.assertEqual(set(cache["overlaps"]), {"periscope"})

    def test_missing_unreadable_and_non_directory_roots(self):
        valid = self.git_repo(self.directory / "valid", "https://github.com/sample/valid")
        file = self.directory / "file"
        self.write(file, "not a folder")
        unreadable = self.git_repo(self.directory / "unreadable", "https://github.com/sample/unreadable")
        original_scandir = os.scandir

        def scandir(path):
            if path == unreadable:
                raise PermissionError
            return original_scandir(path)

        with patch.object(os, "scandir", scandir):
            cache = self.snapshot((file, "cloned"), (self.directory / "missing", "cloned"),
                                  (unreadable, "cloned"), (valid, "cloned"))
        self.assertEqual(set(cache["repos"]), {"sample/valid"})
        self.assertEqual(cache["stats"]["roots_scanned"], 1)
        self.assertEqual(cache["stats"]["roots_skipped"], 3)

    def test_external_manifest_merges_only_exact_versioned_entries(self):
        cloned = self.git_repo(self.directory / "cloned", "https://github.com/sample/shared")
        manifest = self.directory / "manifest.json"
        document = {"schema": 1, "repos": {
            "Sample/Shared": {"status": "installed", "count": 2, "source_kind": "private-location"},
            "sample/another": {"status": "cloned"},
            "https://github.com/sample/rejected": {"status": "installed"},
            "sample/missing-status": {},
            "sample/bad-count": {"status": "installed", "count": True},
            str(self.directory): {"status": "installed"},
        }, "overlaps": {"unverified": {"count": 1}}}
        self.write(manifest, json.dumps(document))
        cache = self.snapshot((cloned, "cloned"), external_manifest_path=manifest)
        self.assertEqual(cache["repos"], {
            "sample/another": {"status": "cloned", "count": 1, "source_kind": "external_manifest"},
            "sample/shared": {"status": "installed", "count": 3, "source_kind": "external_manifest"},
        })
        self.assertEqual(cache["overlaps"], {})
        self.assertNotIn("private-location", json.dumps(cache))

        for bad_schema in (True, 2, "1"):
            self.write(manifest, json.dumps(dict(document, schema=bad_schema)))
            self.assertEqual(self.snapshot(external_manifest_path=manifest)["repos"], {})
        self.assertEqual(self.snapshot(external_manifest_path=manifest.with_suffix(".missing"))["repos"], {})

    def test_external_manifest_size_cap_includes_boundary(self):
        manifest = self.directory / "manifest.json"
        valid = b'{"schema":1,"repos":{"sample/capped":{"status":"installed"}}}'
        max_size = 2 * 1024 * 1024
        manifest.write_bytes(valid.ljust(max_size))
        self.assertIn("sample/capped", self.snapshot(external_manifest_path=manifest)["repos"])
        manifest.write_bytes(valid.ljust(max_size + 1))
        self.assertEqual(self.snapshot(external_manifest_path=manifest)["repos"], {})

    def test_cache_round_trip_permissions_and_ttl(self):
        repo = self.git_repo(self.directory / "checkout", "https://github.com/sample/cached")
        payload = self.snapshot((repo, "installed"))
        path = self.directory / "cache" / "installs.json"
        scanner.write_installs_cache(path, payload)
        self.assertEqual(scanner.read_installs_cache(path, now=NOW), dict(payload, stale=False, missing=False))
        self.assertFalse(scanner.read_installs_cache(path, now=NOW + timedelta(seconds=900))["stale"])
        stale = scanner.read_installs_cache(path, now=NOW + timedelta(seconds=901))
        self.assertTrue(stale["stale"])
        self.assertFalse(stale["missing"])
        self.assertEqual(stale["repos"], payload["repos"])
        self.assertTrue(scanner.read_installs_cache(path, now=NOW - timedelta(seconds=1))["stale"])
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_unavailable_and_malformed_cache_falls_back_cleanly(self):
        path = self.directory / "cache.json"
        self.assertEqual(scanner.read_installs_cache(path, now=NOW), MISSING_CACHE)
        self.assertEqual(scanner.read_installs_cache(self.directory, now=NOW), MISSING_CACHE)
        for document in (
            "{",
            json.dumps(dict(self.snapshot(), schema=True)),
            json.dumps(dict(self.snapshot(), generated_at="yesterday")),
            json.dumps(dict(self.snapshot(), repos={"sample/x": {"status": "installed"}})),
        ):
            self.write(path, document)
            self.assertEqual(scanner.read_installs_cache(path, now=NOW), MISSING_CACHE)
        with patch.object(Path, "open", side_effect=PermissionError):
            self.assertEqual(scanner.read_installs_cache(path, now=NOW), MISSING_CACHE)
        self.assertEqual(scanner.match_repo_install_status(MISSING_CACHE, "sample/cache"),
                         {"status": None, "source_kind": None})

    def test_failed_atomic_replace_keeps_previous_cache_and_cleans_temp_file(self):
        path = self.directory / "cache.json"
        payload = self.snapshot()
        scanner.write_installs_cache(path, payload)
        before = path.read_bytes()
        with patch.object(os, "replace", side_effect=OSError(str(path))):
            with self.assertRaisesRegex(OSError, "^Cannot write the local installs cache"):
                scanner.write_installs_cache(path, payload)
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(list(self.directory.iterdir()), [path])

    def run_cli(self, *args, scripts=SCRIPTS, dry_run=False):
        env = dict(os.environ)
        env.pop("DRY_RUN", None)
        if dry_run:
            env["DRY_RUN"] = "1"
        return subprocess.run(
            [sys.executable, str(scripts / "gitradar-local-installs.py"), *args],
            cwd=self.directory, env=env, capture_output=True, text=True, timeout=20,
        )

    def test_cli_uses_settings_relative_paths_and_dry_run_preserves_files(self):
        self.git_repo(self.directory / "installed", "https://github.com/sample/command")
        settings = self.directory / "settings.json"
        manifest = self.directory / "manifest.json"
        self.write(manifest, '{"schema":1,"repos":{"sample/external":{"status":"cloned"}}}')
        self.write(settings, json.dumps({"local_installs": {
            "roots": [{"path": "installed", "kind": "installed"}],
            "cache_path": "new-cache/installs.json",
            "external_manifest_path": "manifest.json",
        }}))
        cache_path = self.directory / "new-cache/installs.json"

        preview = self.run_cli("--settings", str(settings), "--dry-run", "--json")
        self.assertEqual(preview.returncode, 0, preview.stderr)
        self.assertEqual(set(json.loads(preview.stdout)["repos"]), {"sample/command", "sample/external"})
        self.assertNotIn(str(self.directory), preview.stdout)
        self.assertFalse(cache_path.parent.exists())
        run = self.run_cli("--settings", str(settings), "--json")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(json.loads(run.stdout), json.loads(cache_path.read_bytes()))
        before = cache_path.read_bytes()
        again = self.run_cli("--settings", str(settings), "--dry-run")
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual(cache_path.read_bytes(), before)

    def test_cli_reuses_fresh_snapshot_until_force_or_expiry_and_previews_live_data(self):
        root = self.directory / "installed"
        settings = self.directory / "settings.json"
        cache = self.directory / "cache.json"
        self.write(settings, json.dumps({"local_installs": {
            "roots": [{"path": root.name, "kind": "installed"}],
            "cache_path": cache.name, "ttl_seconds": 60,
        }}))

        def snapshot(*flags):
            run = self.run_cli("--settings", str(settings), "--json", *flags)
            self.assertEqual(run.returncode, 0, run.stderr)
            return json.loads(run.stdout)

        self.git_repo(root, "https://github.com/sample/first")
        first = snapshot()
        self.git_repo(root, "https://github.com/sample/second")
        original = cache.read_bytes(), cache.stat().st_mtime_ns
        self.assertEqual(snapshot(), first)
        self.assertIn("Fresh cache:", self.run_cli("--settings", str(settings)).stdout)
        self.assertEqual(list(snapshot("--dry-run")["repos"]), ["sample/second"])
        self.assertEqual((cache.read_bytes(), cache.stat().st_mtime_ns), original)
        forced = snapshot("--force")
        self.assertEqual(list(forced["repos"]), ["sample/second"])
        self.assertEqual(json.loads(cache.read_bytes()), forced)
        self.git_repo(root, "https://github.com/sample/third")
        expired = datetime.now(timezone.utc) - timedelta(seconds=120)
        self.write(cache, json.dumps(dict(forced, generated_at=expired.isoformat())))
        self.assertEqual(list(snapshot()["repos"]), ["sample/third"])

    def test_cli_settings_and_argument_errors_omit_private_values(self):
        bad_path = self.directory / "private-settings.json"
        for args in (("--settings", str(bad_path)), (str(bad_path),)):
            run = self.run_cli(*args, "--json")
            self.assertEqual(run.returncode, 2)
            self.assertEqual(run.stdout, "")
            self.assertNotIn("private-settings", run.stderr)
            self.assertNotIn(str(self.directory), run.stderr)

    def test_cli_rejects_an_explicitly_empty_settings_path(self):
        scripts = self.directory / "scripts"
        scripts.mkdir()
        for name in ("gitradar-local-installs.py", "gitradar_local_installs.py", "gitradar-discover.py"):
            shutil.copyfile(SCRIPTS / name, scripts / name)

        run = self.run_cli("--settings", "", "--json", scripts=scripts)
        self.assertEqual(run.returncode, 2)
        self.assertEqual(run.stdout, "")
        self.assertFalse((self.directory / "data" / "local-installs.json").exists())

    def test_cli_environment_dry_run_still_emits_json_without_writing(self):
        installed = self.git_repo(self.directory / "installed", "https://github.com/sample/environment")
        settings = self.directory / "settings.json"
        cache = self.directory / "installs.json"
        self.write(cache, "preexisting cache")
        self.write(settings, json.dumps({"local_installs": {
            "roots": [{"path": installed.name, "kind": "installed"}],
            "cache_path": cache.name,
        }}))

        run = self.run_cli("--settings", str(settings), "--json", dry_run=True)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(set(json.loads(run.stdout)["repos"]), {"sample/environment"})
        self.assertEqual(cache.read_text(encoding="utf-8"), "preexisting cache")


if __name__ == "__main__":
    unittest.main()
