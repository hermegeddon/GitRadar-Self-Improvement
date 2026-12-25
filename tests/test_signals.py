"""Exercise the signals CLI against real commit bindings and an offline GitHub fixture."""

import hashlib
import importlib.util
import json
import os
import re
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import Request


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
spec = importlib.util.spec_from_file_location("signals_cli", SCRIPTS / "gitradar-signals.py")
cli = importlib.util.module_from_spec(spec)
sys.path.insert(0, str(SCRIPTS))
try:
    spec.loader.exec_module(cli)
finally:
    sys.path.pop(0)


def response(body, headers=None, status=200):
    data = body if isinstance(body, bytes) else json.dumps(body).encode()
    result = BytesIO(data)
    result.headers = headers or {}
    result.status = status
    return result


class TransportTests(unittest.TestCase):
    def test_token_precedence_and_no_search_or_anonymous_fallback(self):
        with patch.dict(os.environ, {"GITHUB_TOKEN": "example"}, clear=True), patch.object(cli.subprocess, "run") as gh:
            self.assertEqual(cli.github_token(), "example")
            gh.assert_not_called()
            del os.environ["GITHUB_TOKEN"]
            gh.return_value.stdout = "from-cli\n"
            self.assertEqual(cli.github_token(), "from-cli")
            self.assertEqual(gh.call_args.args[0], ["gh", "auth", "token"])
            os.environ["GITHUB_SEARCH_TOKEN"] = "ignored"
            gh.side_effect = FileNotFoundError()
            with self.assertRaises(ValueError):
                cli.github_token()

    def test_redirect_auth_scope(self):
        handler = cli.SafeRedirect()
        request = Request("https://api.github.com/repos/a/b", headers={"Authorization": "Bearer example"})
        for code in (301, 307):
            same = handler.redirect_request(request, None, code, "", {}, "https://api.github.com/repos/a/c")
            self.assertEqual(same.get_header("Authorization"), "Bearer example")
            for host in ("github.com", "api.github.com.example.org", "api.github.com:9999"):
                other = handler.redirect_request(request, None, code, "", {}, f"https://{host}/repo")
                self.assertFalse(other.has_header("Authorization"))
            self.assertIsNone(handler.redirect_request(request, None, code, "", {}, "http://api.github.com/repo"))

    def test_rate_limit_and_timeout(self):
        api = cli.GitHub("example", "test")
        answers = [HTTPError("", 429, "", {"Retry-After": "5"}, None),
                   response({"data": {}}), TimeoutError("private")]
        with (patch.object(cli.urllib.request, "urlopen", side_effect=answers),
              patch.object(cli.time, "sleep") as sleep, patch.object(cli.time, "monotonic", return_value=100)):
            self.assertEqual(api.graphql("query"), {"data": {}})
            sleep.assert_called_once_with(5)
            with self.assertRaises(cli.FetchError) as exc:
                api.graphql("query")
            self.assertEqual(exc.exception.status, "timeout")
            self.assertNotIn("private", str(exc.exception))
        with patch.object(cli.time, "time", return_value=30):
            self.assertEqual(cli.retry_delay({"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "37"}), 7)

    def test_transport_only_consumes_replayable_fields_and_text(self):
        spec = importlib.util.spec_from_file_location("signals_replay", SCRIPTS / "gitradar-replay.py")
        replay = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(replay)
        fields = dict.fromkeys(cli.REPLAY_FIELDS, "example")
        self.assertEqual(dict(replay.keep_response_headers(fields.items())), fields)
        self.assertEqual(cli.replay_fields(response({}, {**fields, "Set-Cookie": "ignored"})), fields)
        for body, fields in [(b"bad\x00", {}), (b"bad", {"Content-Encoding": "gzip"}),
                             (b'{"encoding":"base64","content":"unreadable"}', {})]:
            with self.assertRaises(cli.FetchError):
                cli.raw_text(body, fields)

        answers = [response([{}], {"Link": '<https://api.github.com/items?page=9>; rel="last"'}),
                   response(b"plain text", {"Content-Type": "text/plain"})]
        events = []
        start = datetime.now(timezone.utc)
        recorder = replay.Recorder(replay.VirtualClock(start), replay.Redactor(), Mock(side_effect=answers),
                                   events.append)
        api = cli.GitHub("example", "test")
        for phase in ("record", "replay"):
            if phase == "replay":
                recorder = replay.Replayer(replay.VirtualClock(start), events, lambda _: None)
            with patch.object(cli.urllib.request, "urlopen", recorder.urlopen):
                self.assertEqual(api.count("a/b", "commits"), 9)
                self.assertEqual(api.readme("a/b", "abc123"), "plain text")
        self.assertFalse(recorder.unused())
        self.assertFalse(recorder.misses)


@unittest.skipUnless(os.name == "posix", "discovery requires POSIX file locking")
class EnrichmentTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.today = datetime.now(timezone.utc).date()
        self.data = self.root / "data"
        self.library = self.root / "library"
        self.output = self.root / "out"
        self.db = self.data / "signals #1.sqlite"
        self.data.mkdir()
        self.library.mkdir()
        self.settings = self.root / "settings.json"
        self.settings.write_text(json.dumps({
            "paths": {"data_dir": "data", "output_dir": "out"},
            "index": {"library_dir": "library"},
            "signals": {"db_path": "data/signals #1.sqlite", "daily_top": 1, "library_cap": 1},
            "scoring": {"stack_path": "stack.json"},
        }))
        (self.root / "stack.json").write_text(json.dumps({
            "languages": {"python": 1}, "frameworks": {}, "ecosystem_keywords": [],
        }))
        self.stars = 1000
        self.push = "2026-01-01T00:00:00Z"
        self.readme = b"Offline tool"
        self.calls = []
        self.opener = Mock()
        self.opener.open.side_effect = self.github
        for context in (patch.object(cli, "build_opener", return_value=self.opener),
                        patch.dict(os.environ, {"GITHUB_TOKEN": "example"})):
            context.start()
            self.addCleanup(context.stop)

    def publish(self, rows, mode="daily", day=None):
        day = (day or self.today).isoformat()
        out = self.output / day
        out.mkdir(parents=True, exist_ok=True)
        payload = self.data / f"discoveries-{mode}.json"
        manifest = out / f"gitradar-manifest-{mode}.json"
        pointer = out / f"gitradar-commit-{mode}.json"
        payload.write_text(json.dumps({"mode": mode, "repos": rows, "stats": {"with_new_activity": 99}}))
        binding = {"mode": mode, "generation": day + "-" + mode,
                   "discoveries_sha256": hashlib.sha256(payload.read_bytes()).hexdigest()}
        manifest.write_text(json.dumps(binding))
        pointer.write_text(json.dumps(dict(binding, status="complete", date=day, discoveries_file=payload.name,
                                           manifest_file=manifest.name,
                                           manifest_sha256=hashlib.sha256(manifest.read_bytes()).hexdigest())))
        return {p: p.read_bytes() for p in (payload, manifest, pointer)}

    def invoke(self, *args):
        original = sys.argv
        self.assertEqual(cli.main(["enrich", "--settings", str(self.settings), *args]), 0)
        self.assertIs(sys.argv, original)

    def github(self, request, data, timeout):
        # A second writer must be able to reserve a transaction during every network call.
        self.assertTrue(self.db.exists())
        with closing(sqlite3.connect(self.db, timeout=0)) as probe:
            probe.execute("BEGIN IMMEDIATE")
            probe.rollback()
        self.assertEqual(request.get_header("Authorization"), "Bearer example")
        path = request.selector
        self.calls.append(path)
        if path == "/graphql":
            query = json.loads(request.data)["query"]
            data = {}
            errors = []
            for alias, repo in re.findall(r'(r\d+): repository\(owner: "[^"]+", name: "([^"]+)"\)', query):
                target = {"oid": "abc123"}
                data[alias] = {"defaultBranchRef": {"name": "main", "target": target}}
                if repo == "broken":
                    errors.append({"path": [alias], "message": "private"})
                if "history(" in query:
                    self.assertIn("history(first: 100, since:", query)
                    target["history"] = {
                        "nodes": [{"committedDate": (self.today - timedelta(days=i)).isoformat()} for i in range(3)],
                        "pageInfo": {"hasNextPage": False},
                    }
                else:
                    data[alias].update(createdAt="2020-01-01T00:00:00Z", pushedAt=self.push,
                                       stargazerCount=self.stars, isFork=False, isArchived=False,
                                       licenseInfo={"spdxId": "MIT"}, description="Tool")
            return response({"data": data, "errors": errors})
        if path.endswith("/git/trees/abc123?recursive=1"):
            return response({"truncated": False, "tree": [{"type": "blob", "path": "install.ps1"}]})
        if path.endswith("/commits?per_page=1"):
            return response([{}], {"Link": '<https://api.github.com/items?page=3>; rel="last"'})
        if path.endswith("/contributors?per_page=1&anon=1"):
            return response([{}])
        if path.startswith("/users/"):
            return response({"created_at": "2020-01-01T00:00:00Z", "followers": 4})
        if path.endswith("/readme?ref=abc123"):
            if isinstance(self.readme, int):
                raise HTTPError(path, self.readme, "private", {}, None)
            return response(self.readme)
        self.fail("unexpected GitHub endpoint " + path)

    def rows(self):
        return cli.signals.read_repo_signals_map(self.db)

    def test_dry_run_and_missing_today_do_not_touch_any_state(self):
        self.invoke()
        files = self.publish([{"full_name": "a/b"}])
        with patch.object(cli, "github_token", side_effect=AssertionError):
            self.invoke("--dry-run")
        self.assertFalse(self.db.exists())
        self.assertEqual(files, {p: p.read_bytes() for p in files})
        self.opener.open.assert_not_called()

    def test_latest_requires_verified_payload_and_manifest(self):
        files = self.publish([{"full_name": "a/b"}], day=self.today - timedelta(days=1))
        payload, manifest, pointer = files
        self.invoke()
        self.assertFalse(self.db.exists())
        for path in files:
            path.write_bytes(b"invalid")
            self.invoke("--from-latest")
            self.assertFalse(self.db.exists())
            path.write_bytes(files[path])
        self.invoke("--from-latest")
        self.assertIn("a/b", self.rows())
        self.assertEqual(files, {p: p.read_bytes() for p in (payload, manifest, pointer)})

    def test_daily_library_cache_star_spike_and_byte_invariance(self):
        files = self.publish([{"full_name": "a/noise", "classification": "NOISE"},
                              {"full_name": "A/B", "language": "Python"}, {"full_name": "a/c"}])
        (self.library / "a-b.md").write_text("---\ntitle: a-b\n---\nhttps://github.com/a/b\n")
        (self.library / "bad.md").write_text("---\nupstream_url: https://github.com.example.org/a/b\ntitle: a/c\n---\n")
        for name in ("d", "e"):
            (self.library / (name + ".md")).write_text(f"---\nupstream_url: https://github.com/Lib/{name}\n---\n")
        self.invoke()
        self.assertEqual(set(self.rows()), {"a/b", "lib/d"})
        row = self.rows()["a/b"]
        self.assertEqual(row["readiness_score"], 75)
        # load_stack merges weight maps, so the other language and framework peaks remain.
        self.assertAlmostEqual(row["relevance_score"], 100 / (30 + 35))
        self.assertEqual(row["star_farm_penalty"], 0)
        self.assertEqual(row["platform_fit"], "windows-ok")
        self.assertEqual(row["buy_in"], "self-contained")
        self.assertEqual(row["contributor_count"], 1)
        self.stars += 1
        self.calls.clear()
        self.invoke()
        self.assertEqual(set(self.rows()), {"a/b", "lib/d", "lib/e"})
        self.assertFalse(any("/repos/a/b/git/trees/" in path for path in self.calls))
        row = self.rows()["a/b"]
        self.assertEqual(row["star_farm_penalty"], 25)
        self.assertEqual(row["readiness_score"], 50)
        self.assertEqual(row["platform_fit"], "windows-ok")
        self.assertEqual(files, {p: p.read_bytes() for p in files})

    def test_batch_sizes_top_override_and_stale_library(self):
        rows = [{"full_name": f"org/item{i}"} for i in range(22)]
        self.publish(rows)
        (self.library / "item.md").write_text("---\ntitle: lib/project\n---\n")
        self.invoke("--top", "20")
        self.assertEqual(len(self.rows()), 21)
        self.assertIn("lib/project", self.rows())
        self.assertNotIn("org/item20", self.rows())
        self.assertEqual(self.calls.count("/graphql"), 4)
        with closing(sqlite3.connect(self.db)) as db:
            db.execute("UPDATE repo_signals SET vitality_checked_at='2000-01-01' WHERE repo_norm='lib/project'")
            db.commit()
        self.invoke("--top", "0")
        self.assertFalse(self.rows()["lib/project"]["vitality_stale"])

    def test_dry_run_does_not_open_existing_database(self):
        self.publish([{"full_name": "a/b"}])
        self.invoke()
        before = {p: p.read_bytes() for p in self.data.iterdir()}
        with patch.object(sqlite3, "connect", side_effect=AssertionError):
            self.invoke("--dry-run")
        self.assertEqual(before, {p: p.read_bytes() for p in self.data.iterdir()})

    def test_weekly_snapshot_survives_daily_refresh_and_alias_failure(self):
        files = self.publish([{"full_name": "a/b", "new_activity": True},
                              {"full_name": "a/c", "new_activity": 1},
                              {"full_name": "a/d", "new_activity": False},
                              {"full_name": "a/broken", "new_activity": True}], mode="weekly")
        self.invoke("--mode", "weekly")
        snapshot = cli.signals.read_latest_weekly_activity(self.db)
        self.assertEqual(set(snapshot), {"a/b", "a/broken"})
        self.assertNotIn("private", self.rows()["a/broken"]["overview_error"])
        self.assertEqual(snapshot["a/b"]["activity_kind"], "new")
        self.publish([{"full_name": "a/b"}])
        self.push = "2026-01-02T00:00:00Z"
        self.invoke()
        self.assertEqual(self.rows()["a/b"]["activity_kind"], "minor_or_code_push")
        self.assertEqual(cli.signals.read_latest_weekly_activity(self.db), snapshot)
        self.assertEqual(files, {p: p.read_bytes() for p in files})

    def test_readme_error_preserves_baseline_and_404_is_measured_empty(self):
        self.publish([{"full_name": "a/b"}])
        self.invoke()
        self.readme = 503
        self.invoke()
        row = self.rows()["a/b"]
        self.assertEqual(row["pitch_error"], "HTTP 503")
        self.assertEqual(row["baseline_readme_pitch_text"], "Offline tool")
        self.readme = 404
        self.invoke()
        row = self.rows()["a/b"]
        self.assertIsNone(row["pitch_error"])
        self.assertEqual(row["baseline_readme_pitch_text"], "")
        self.assertEqual(row["activity_kind"], "substantive_update")
        self.assertEqual(row["buy_in"], "unknown")
