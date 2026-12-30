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


TESTS_DIR = str(Path(__file__).resolve().parent)
if TESTS_DIR not in sys.path:
    sys.path.insert(0, TESTS_DIR)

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
    def test_optional_overview_reference_types_and_quarantine_flags(self):
        data = dict(createdAt="2026-01-01", pushedAt=None, stargazerCount=50, isFork=False,
                    isArchived=False, defaultBranchRef=None, licenseInfo=None)
        for key, value in [("nameWithOwner", 1), ("databaseId", False), ("forkCount", "0"), ("parent", [])]:
            with self.subTest(key=key), self.assertRaises(cli.FetchError):
                cli.overview_fields(dict(data, **{key: value}))
        now = datetime.now(timezone.utc)
        overview = cli.overview_fields(dict(data, nameWithOwner="Young/Copy", databaseId=42, forkCount=0))
        changes = dict(overview=overview, tree=dict(tree_truncated=False, commit_count=15, test_count=1),
                       owner=dict(owner_created_at=now.isoformat(), owner_followers=2), scores={})
        cli.finish_lineage("young/copy", changes, {}, data, ([], False), "", [], now)
        self.assertEqual(changes["lineage"]["lineage_kind"], "suspected_impersonator")
        self.assertIn("suspected_impersonator", json.loads(changes["scores"]["caution_flags_json"]))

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
        request.add_unredirected_header("Host", "api.github.com")
        request.add_unredirected_header("X-Private", "one request only")
        for code in (301, 307):
            same = handler.redirect_request(request, None, code, "", {}, "https://api.github.com/repos/a/c")
            self.assertEqual(same.get_header("Authorization"), "Bearer example")
            for host in ("github.com", "api.github.com.example.org", "api.github.com:9999"):
                other = handler.redirect_request(request, None, code, "", {}, f"https://{host}/repo")
                self.assertFalse(other.has_header("Authorization"))
                self.assertFalse(other.has_header("Host"))
                self.assertFalse(other.has_header("X-private"))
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

    def test_excessive_retry_wait_stops_requests_without_sleep(self):
        for status in (403, 429, 503):
            api = cli.GitHub("example", "test")
            error = HTTPError("", status, "", {"Retry-After": "3600"}, None)
            with (patch.object(cli.urllib.request, "urlopen", side_effect=error) as fetch,
                  patch.object(cli.time, "sleep") as sleep):
                for _ in range(2):
                    with self.assertRaisesRegex(cli.FetchError, "rate limit wait exceeds cap") as caught:
                        api.graphql("query")
                    self.assertEqual(caught.exception.status, status)
                self.assertEqual(api.resume_at, 0)
                fetch.assert_called_once()
                sleep.assert_not_called()

    def test_long_reset_after_success_cannot_delay_next_call(self):
        api = cli.GitHub("example", "test")
        fields = {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "3601"}
        with (patch.object(cli.urllib.request, "urlopen", return_value=response({}, fields)),
              patch.object(cli.time, "time", return_value=1), patch.object(cli.time, "sleep") as sleep):
            self.assertEqual(api.graphql("query"), {})
            with self.assertRaisesRegex(cli.FetchError, "rate limit wait exceeds cap"):
                api.graphql("query")
            sleep.assert_not_called()

    def test_manifest_request_keeps_case_and_reads_only_the_allowed_prefix(self):
        api = cli.GitHub("example", "test")
        body = response(b"x" * 70000)
        with patch.object(cli.urllib.request, "urlopen", return_value=body) as fetch:
            raw = api.manifest("a/pack", "abc123", "Skills/Tool A/SKILL.md")
        self.assertEqual(len(raw), cli.subjects.MAX_MANIFEST_BYTES + 1)
        self.assertEqual(fetch.call_args.args[0].selector, "/repos/a/pack/contents/Skills/Tool%20A/SKILL.md?ref=abc123")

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
        self.description = "Tool"
        self.overview_extra = {}
        self.upstreams = []
        self.reference_error = None
        self.commits_error = None
        self.unavailable_paths = set()
        self.owner_created = "2020-01-01T00:00:00Z"
        self.paths = ["install.ps1"]
        self.truncated_paths = set()
        self.topics = []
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
        if path in self.unavailable_paths:
            raise HTTPError(path, 502, "private", {}, None)
        if path == "/graphql":
            query = json.loads(request.data)["query"]
            if "search(" in query:
                return response({"data": {"s0": {"nodes": self.upstreams}}})
            if self.reference_error and cli.signals.UPSTREAM_REF in query:
                return response({"data": {"r0": None}, "errors": [{"type": self.reference_error, "path": ["r0"]}]})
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
                                       licenseInfo={"spdxId": "MIT"}, description=self.description,
                                       repositoryTopics={"nodes": [{"topic": {"name": t}} for t in self.topics]})
                    data[alias].update(self.overview_extra)
            return response({"data": data, "errors": errors})
        if path.endswith("/git/trees/abc123?recursive=1"):
            return response({"truncated": path in self.truncated_paths,
                             "tree": [{"type": "blob", "path": p} for p in self.paths]})
        if path.endswith("/commits?per_page=1"):
            if self.commits_error:
                raise HTTPError(path, self.commits_error, "private", {}, None)
            return response([{}], {"Link": '<https://api.github.com/items?page=3>; rel="last"'})
        if path.endswith("/contributors?per_page=1&anon=1"):
            return response([{}])
        if path.startswith("/users/"):
            return response({"created_at": self.owner_created, "followers": 4})
        if path.endswith("/readme?ref=abc123") or (
                path.endswith("/readme") and self.overview_extra.get("defaultBranchRef", {}) is None):
            if isinstance(self.readme, int):
                raise HTTPError(path, self.readme, "private", {}, None)
            return response(self.readme)
        self.fail("unexpected GitHub endpoint " + path)

    def rows(self):
        return cli.signals.read_repo_signals_map(self.db)

    def publish_widgetry(self, *, stars, forks, matching_source=True):
        self.stars = stars
        self.overview_extra = dict(databaseId=1, nameWithOwner="lure/widgetry", forkCount=forks)
        if matching_source:
            self.upstreams = [dict(databaseId=2, nameWithOwner="source/widgetry", createdAt="2018-01-01",
                                   stargazerCount=5000, description=self.description)]
        self.publish([{"full_name": "lure/widgetry"}])
        listing = self.output / self.today.isoformat() / "gitradar-repos-daily.txt"
        listing.write_text("[REPO] lure/widgetry | score:90\n")

    def assert_quarantined(self, error=None):
        row = self.rows()["lure/widgetry"]
        self.assertEqual(row["lineage_kind"], "suspected_impersonator")
        self.assertIsNone(row["canonical_repo"])
        self.assertIn("suspected_impersonator", json.loads(row["caution_flags_json"]))
        self.assertEqual(row["lineage_error"], error)
        return row

    def test_subject_discovery_decodes_manifests_and_retries_failures(self):
        self.publish([{"full_name": "a/pack"}])
        self.paths = ["Skills/One/SKILL.md", "Skills/Two/SKILL.md"]
        with patch.object(cli.GitHub, "manifest", side_effect=cli.FetchError("offline")):
            self.invoke()
        self.assertEqual(self.rows()["a/pack"]["subjects_error"], "offline")
        raw = b"---\nname: My tool\ndescription: Helpful\n---\nMoved to https://github.com/org/new\n"
        with patch.object(cli.GitHub, "manifest", return_value=raw) as fetch:
            self.invoke()
            self.invoke()
        self.assertEqual(fetch.call_count, 2)
        self.assertIn(fetch.call_args.args[-1], self.paths)
        by_repo, _ = cli.signals.read_repo_subjects_map(self.db)
        self.assertEqual(by_repo["a/pack"][0]["name"], "My tool")
        self.assertEqual(cli.signals.read_subject_relations(self.db)[0]["verified"], 0)
        self.assertIsNone(self.rows()["a/pack"]["subjects_error"])

    def test_unusable_trees_do_not_spend_the_subject_budget(self):
        settings = json.loads(self.settings.read_text())
        settings["signals"]["subjects_cap"] = 1
        self.settings.write_text(json.dumps(settings))
        self.publish([{"full_name": name} for name in ("a/bad", "a/big", "b/ok", "c/down")])
        self.paths = ["skills/one/SKILL.md", "skills/two/SKILL.md"]
        for name in ("a/bad", "c/down"):
            self.unavailable_paths.add(f"/repos/{name}/git/trees/abc123?recursive=1")
        self.truncated_paths.add("/repos/a/big/git/trees/abc123?recursive=1")
        with patch.object(cli.GitHub, "manifest", return_value=b""):
            self.invoke("--top", "4")
        rows = self.rows()
        self.assertEqual(rows["a/bad"]["subjects_error"], "tree unavailable")
        self.assertEqual(rows["a/big"]["subjects_error"], "tree truncated")
        self.assertEqual(rows["b/ok"]["subjects_count"], 2)
        self.assertEqual(rows["c/down"]["subjects_error"], "tree unavailable")

    def test_zero_subjects_cap_skips_truncated_tree_errors(self):
        settings = json.loads(self.settings.read_text())
        settings["signals"]["subjects_cap"] = 0
        self.settings.write_text(json.dumps(settings))
        self.publish([{"full_name": "a/big"}])
        self.paths = ["skills/one/SKILL.md", "skills/two/SKILL.md"]
        self.truncated_paths.add("/repos/a/big/git/trees/abc123?recursive=1")
        with patch("builtins.print") as output:
            self.invoke()
        row = self.rows()["a/big"]
        self.assertIsNone(row["subjects_error"])
        self.assertIsNone(row["subjects_head_sha"])
        output.assert_any_call("Processed 1 repositories for " + self.today.isoformat() + "-daily, 0 with errors.")

    def test_truncated_tree_keeps_last_complete_subjects_and_relations(self):
        self.publish([{"full_name": "a/pack"}])
        self.paths = [f"skills/{name}/SKILL.md" for name in ("one", "two", "three")]
        with patch.object(cli.GitHub, "manifest", return_value=b"Moved to https://github.com/org/new"):
            self.invoke()
        subjects = cli.signals.read_repo_subjects_map(self.db)[1]
        edges = cli.signals.read_subject_relations(self.db)
        self.assertEqual((len(subjects), len(edges)), (3, 3))
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE repo_signals SET subjects_head_sha='previous', tree_head_sha='previous'")
        self.truncated_paths.add("/repos/a/pack/git/trees/abc123?recursive=1")
        self.paths = self.paths[:1]
        self.calls.clear()
        self.invoke()
        self.invoke()
        self.assertEqual(sum("/git/trees/" in path for path in self.calls), 1)
        row = self.rows()["a/pack"]
        self.assertEqual((row["subjects_head_sha"], row["subjects_error"]), ("previous", "tree truncated"))
        self.assertEqual(cli.signals.read_repo_subjects_map(self.db)[1], subjects)
        self.assertEqual(cli.signals.read_subject_relations(self.db), edges)

    def test_extra_subject_fetch_refuses_a_truncated_tree_and_partial_pointers(self):
        api = Mock()
        api.tree.return_value = ([], {"tree_truncated": True})
        with self.assertRaisesRegex(cli.FetchError, "tree truncated"):
            cli.fetch_subjects(api, "a/pack", {}, None)
        tail = b"\nMoved to https://github.com/org/important-tool-v2"
        api.manifest.return_value = b"x" * (65545 - len(tail)) + tail
        paths = ["skills/one/SKILL.md", "skills/two/SKILL.md"]
        rows = cli.fetch_subjects(api, "a/pack", {"head_sha": "abc123"}, paths)
        self.assertEqual([r["relations"] for r in rows], [[], []])

    def test_enrich_top_does_not_raise_rubric_cap_but_explicit_rubric_top_does(self):
        self.publish([{"full_name": f"a/tool{i}"} for i in range(6)])
        settings = json.loads(self.settings.read_text())
        settings["signals"].update(rubric_enabled=True, rubric_cap=2)
        self.settings.write_text(json.dumps(settings))
        with patch.object(cli.rubric, "score_batch", return_value=({}, {"errors": {}})) as score:
            self.invoke("--top", "50")
            self.assertEqual(len(score.call_args.args[0]), 2)
            self.assertEqual(cli.main(["rubric", "--settings", str(self.settings), "--top", "5"]), 0)
            self.assertEqual(len(score.call_args.args[0]), 5)

    def test_skip_unreadable_and_blank_rubric_inputs_and_retry_failures_last(self):
        with closing(cli.signals.open_writer(self.db)) as db, db:
            for key in ("a/retry", "b/clean", "c/unavailable", "d/blank"):
                cli.signals.upsert_family(db, key, "overview", {
                    "description_text": " " if key == "d/blank" else "Tool",
                    "overview_error": "not found" if key == "c/unavailable" else None})
            cli.signals.upsert_family(db, "a/retry", "rubric", {"rubric_error": "timeout"})
        with patch.object(cli.rubric, "score_batch", return_value=({}, {"errors": {}})) as score:
            self.assertEqual(cli.main(["rubric", "--settings", str(self.settings)]), 0)
            self.assertEqual(list(score.call_args.args[0]), ["b/clean", "a/retry"])

    def test_rubric_reads_only_eligible_pending_rows_with_anchors(self):
        self.publish([{"full_name": "a/pack"}])
        self.invoke()
        self.assertEqual(self.rows()["a/pack"]["subjects_count"], 0)
        with closing(cli.signals.open_writer(self.db)) as db, db:
            cli.signals.upsert_family(db, "a/archived", "overview", {"is_archived": 1})
        args = ["rubric", "--settings", str(self.settings)]
        with patch.object(cli.rubric, "score_batch") as score:
            score.return_value = {}, {"errors": {"a/pack": "unavailable"}}
            self.assertEqual(cli.main(args), 0)
            self.assertEqual(self.rows()["a/pack"]["rubric_error"], "unavailable")
            self.assertEqual(list(score.call_args.args[0]), ["a/pack"])
            self.assertEqual(len(score.call_args.kwargs["anchors"]), 2)
            score.return_value = {"a/pack": {"rubric_total": 7, "hook": "sample"}}, {"errors": {}}
            self.assertEqual(cli.main(args), 0)
            self.assertEqual(cli.main(args), 0)
            self.assertEqual(score.call_count, 2)
        row = self.rows()["a/pack"]
        self.assertEqual((row["rubric_total"], row["rubric_error"], row["hook"]), (7, None, "sample"))
        self.assertEqual(row["rubric_pitch_sha256"], row["readme_pitch_sha256"])

    def test_enabled_enrichment_rechecks_changed_pitches_but_never_on_dry_run(self):
        self.publish([{"full_name": "a/pack"}])
        self.invoke()
        settings = json.loads(self.settings.read_text())
        settings["signals"]["rubric_enabled"] = True
        self.settings.write_text(json.dumps(settings))
        with closing(cli.signals.open_writer(self.db)) as db, db:
            cli.signals.upsert_family(db, "a/other", "overview", {"description_text": "Published tool"})
            cli.signals.upsert_family(db, "a/other", "rubric", {"rubric_total": 4, "rubric_pitch_sha256": "old"})
            cli.signals.upsert_family(db, "a/other", "pitch", {"readme_pitch_sha256": "new", "pitch_similarity": 0.95})
        with patch.object(cli.rubric, "score_batch", return_value=({}, {"errors": {}})) as score:
            self.invoke("--dry-run")
            score.assert_not_called()
            self.invoke()
            self.assertEqual(score.call_args.kwargs["changed_keys"], {"a/other"})
            self.assertEqual(len(score.call_args.kwargs["anchors"]), 2)

    def test_readme_outage_cannot_replace_quarantined_template_with_shadow_clone(self):
        self.publish_widgetry(stars=40, forks=2)
        self.readme = b"Adapted from a trending project"
        self.invoke()
        first = self.assert_quarantined()
        self.assertEqual(first["parent_repo"], "source/widgetry")
        self.readme = 503
        self.invoke()
        second = self.assert_quarantined("README unavailable for lineage")
        self.assertEqual(second["lineage_checked_at"], first["lineage_checked_at"])
        self.assertNotIn("source/widgetry", self.rows())

    def check_commit_count_outage(self):
        self.invoke()
        first = self.assert_quarantined()
        self.assertEqual(first["commit_count"], 3)
        self.push = "2026-01-03T00:00:00Z"
        self.commits_error = 502
        self.calls.clear()
        self.invoke()
        self.assertIn("/repos/lure/widgetry/commits?per_page=1", self.calls)
        failed = self.assert_quarantined("commit count unavailable")
        self.assertEqual(failed["commit_count"], first["commit_count"])
        self.assertEqual(failed["lineage_checked_at"], first["lineage_checked_at"])

        # A cached tree with a retained count must still retry the missing measurement.
        self.calls.clear()
        self.commits_error = None
        self.invoke("--backfill-queue")
        self.assertIn("/repos/lure/widgetry/commits?per_page=1", self.calls)
        self.assertFalse(any("/git/trees/" in path for path in self.calls))
        self.assert_quarantined()

    def test_commits_502_preserves_young_owner_quarantine(self):
        self.publish_widgetry(stars=60, forks=0, matching_source=False)
        self.owner_created = self.today.isoformat()
        self.check_commit_count_outage()

    def test_commits_502_preserves_upstream_matched_quarantine(self):
        self.publish_widgetry(stars=60, forks=0)
        self.check_commit_count_outage()

    def check_first_metadata_outage(self, path, diagnostic):
        self.publish_widgetry(stars=60, forks=0, matching_source=False)
        self.owner_created = self.today.isoformat()
        self.unavailable_paths.add(path)
        self.invoke()
        previous = self.rows()
        row = previous["lure/widgetry"]
        self.assertEqual(row["lineage_kind"], "canonical")
        self.assertEqual(row["lineage_error"], diagnostic)
        self.assertFalse(row["vitality_stale"])

        # Priority 3 follows even an ordinary unmeasured repo listed later.
        radar = cli.load_radar(str(self.settings), "daily")
        listing = self.output / self.today.isoformat() / "gitradar-repos-daily.txt"
        original = listing.read_text()
        listing.write_text(original + "[REPO] solo/plain | score:10\n")
        self.assertEqual(list(cli.queue_targets(radar, previous, {}, 2)), ["solo/plain", "lure/widgetry"])
        listing.write_text(original)

        self.unavailable_paths.clear()
        self.calls.clear()
        self.invoke("--backfill-queue")
        self.assertIn(path, self.calls)
        self.assert_quarantined()
        self.assertNotIn("lure/widgetry", cli.queue_targets(radar, self.rows(), {}, 1))

    def test_first_owner_502_retries_young_owner_check(self):
        self.check_first_metadata_outage("/users/lure", "owner metadata unavailable")

    def test_first_tree_502_retries_young_owner_check(self):
        self.check_first_metadata_outage("/repos/lure/widgetry/git/trees/abc123?recursive=1",
                                         "tree metadata unavailable")

    def test_empty_repository_without_default_branch_does_not_requeue(self):
        self.publish_widgetry(stars=0, forks=0, matching_source=False)
        self.overview_extra["defaultBranchRef"] = None
        self.readme = 404
        self.invoke()
        self.assertIn("/repos/lure/widgetry/readme", self.calls)
        previous = self.rows()
        row = previous["lure/widgetry"]
        self.assertEqual(row["tree_error"], "no default branch")
        self.assertIsNone(row["lineage_error"])
        radar = cli.load_radar(str(self.settings), "daily")
        self.assertNotIn("lure/widgetry", cli.queue_targets(radar, previous, {}, 1))
        self.calls.clear()
        self.invoke("--backfill-queue")
        self.assertEqual(self.calls, [])

    def test_failed_refresh_uses_saved_owner_and_tree_for_lineage(self):
        self.publish_widgetry(stars=60, forks=0, matching_source=False)
        self.invoke()
        first = self.rows()["lure/widgetry"]
        self.push = "2026-01-03T00:00:00Z"
        self.unavailable_paths.update({"/users/lure", "/repos/lure/widgetry/git/trees/abc123?recursive=1"})
        self.invoke()
        row = self.rows()["lure/widgetry"]
        self.assertTrue(row["owner_error"])
        self.assertTrue(row["tree_error"])
        for column in ("owner_created_at", "tree_truncated", "commit_count"):
            self.assertIsNotNone(first[column])
            self.assertEqual(row[column], first[column])
        self.assertEqual(row["lineage_kind"], "canonical")
        self.assertIsNone(row["lineage_error"])

    def test_missing_count_on_cached_tree_keeps_retry_diagnostic(self):
        self.publish_widgetry(stars=60, forks=0, matching_source=False)
        self.commits_error = 502
        self.invoke()
        self.calls.clear()
        self.invoke("--backfill-queue")
        self.assertIn("/repos/lure/widgetry/commits?per_page=1", self.calls)
        self.assertFalse(any("/git/trees/" in path for path in self.calls))
        self.assertEqual(self.rows()["lure/widgetry"]["lineage_error"], "commit count unavailable")

    def test_missing_upstream_reference_does_not_requeue(self):
        self.publish_widgetry(stars=40, forks=2, matching_source=False)
        self.description = "fork of deleted/thing"
        self.reference_error = "NOT_FOUND"
        self.invoke()
        row = self.rows()["lure/widgetry"]
        self.assertEqual(row["lineage_kind"], "canonical")
        self.assertIsNone(row["lineage_error"])
        self.calls.clear()
        self.invoke("--backfill-queue")
        self.assertEqual(self.calls, [])

    def test_internal_reference_error_keeps_quarantine(self):
        self.publish_widgetry(stars=60, forks=0)
        self.invoke()
        self.assert_quarantined()
        self.upstreams = []
        self.description = "fork of source/widgetry"
        self.reference_error = "INTERNAL"
        self.invoke()
        self.assert_quarantined("upstream reference unavailable")

    def test_lineage_only_retries_follow_all_unmeasured_priorities(self):
        day = self.output / self.today.isoformat()
        day.mkdir(parents=True)
        (day / "gitradar-repos-daily.txt").write_text(
            "[REPO] retry/widget | score:99\n  Description: clone\n"
            "[REPO] solo/plain | score:90\n[REPO] solo/related | score:80\n  Description: mirror\n"
            "[REPO] other/widget | score:70\n")
        radar = cli.load_radar(str(self.settings), "daily")
        previous = {"retry/widget": dict(lineage_kind="canonical", vitality_stale=False,
                                         lineage_error="upstream search unavailable")}
        self.assertEqual(list(cli.queue_targets(radar, previous, {}, 4)),
                         ["other/widget", "solo/related", "solo/plain", "retry/widget"])
        previous["retry/widget"]["vitality_stale"] = True
        self.assertEqual(list(cli.queue_targets(radar, previous, {}, 1)), ["retry/widget"])

    def test_queue_priority_requires_another_repo_with_the_same_basename(self):
        for offset, names in enumerate([["solo/repeated", "solo/hasrow", "a/dupe-tool", "b/dupe-tool"],
                                        ["Solo/Repeated"]]):
            day = self.output / (self.today - timedelta(days=offset)).isoformat()
            day.mkdir(parents=True)
            (day / "gitradar-repos-daily.txt").write_text("".join(f"[REPO] {name} | score:90\n" for name in names))
        radar = cli.load_radar(str(self.settings), "daily")
        previous = {"solo/hasrow": {"vitality_stale": True}}
        marks = {"solo/repeated": {"want": True}}
        targets = cli.queue_targets(radar, previous, marks, 2, {"solo/hasrow"})
        self.assertEqual(list(targets), ["a/dupe-tool", "b/dupe-tool"])
        for sources in [({"other/hasrow": {}}, {}, ()), ({}, {"other/hasrow": {}}, ()), ({}, {}, {"other/hasrow"})]:
            previous, marks, library = sources
            self.assertEqual(list(cli.queue_targets(radar, previous, marks, 1, library)), ["solo/hasrow"])

    def test_incomplete_evidence_preserves_quarantine_and_requeues_fresh_rows(self):
        name = "copy/widget"
        self.publish([{"full_name": name}])
        listing = self.output / self.today.isoformat() / "gitradar-repos-daily.txt"
        listing.write_text(f"[REPO] {name} | score:90\n")
        radar = cli.load_radar(str(self.settings), "daily")
        overview = dict(createdAt="2020-01-01", pushedAt=self.push, stargazerCount=60, nameWithOwner=name,
                        databaseId=11, forkCount=2, isFork=False, isArchived=False, licenseInfo=None,
                        defaultBranchRef={"name": "main", "target": {"oid": "abc123"}})

        def batch(selections):
            if name in selections:
                return {name: overview}
            self.assertEqual(selections, {"legit/tool": cli.signals.UPSTREAM_REF})
            return {"legit/tool": cli.FetchError("GraphQL repository unavailable")}

        def search(query):
            self.assertIn("search(", query)
            if failure == "search":
                raise cli.FetchError("remote text", 502)
            return {"data": {"s0": {"nodes": []}}}

        with (patch.object(cli.signals.GraphQL, "batch", side_effect=batch),
              patch.object(cli.signals.GraphQL, "histories", return_value={}),
              patch.object(cli.GitHub, "graphql", side_effect=search)):
            failure = "search"
            self.invoke()
            first = self.rows()[name]
            self.assertEqual(first["lineage_kind"], "canonical")
            self.assertEqual(first["lineage_error"], "upstream search unavailable")
            with closing(cli.signals.open_writer(self.db)) as db:
                cli.signals.upsert_family(db, name, "lineage", dict(
                    lineage_kind="suspected_impersonator", parent_repo="legit/tool", post_fork_commit_days=3,
                    lineage_checked_at="2026-01-01", lineage_error=None))
                db.commit()
            for failure, diagnostic in [("search", "upstream search unavailable"),
                                        ("ref", "upstream reference unavailable"),
                                        ("readme", "README unavailable for lineage")]:
                with self.subTest(failure=failure):
                    overview["description"] = "mirror of legit/tool" if failure == "ref" else ""
                    self.readme = 503 if failure == "readme" else b"tool"
                    self.invoke()
                    row = self.rows()[name]
                    self.assertEqual(row["lineage_kind"], "suspected_impersonator")
                    self.assertIn("suspected_impersonator", json.loads(row["caution_flags_json"]))
                    self.assertEqual(row["lineage_error"], diagnostic)
                    self.assertEqual((row["parent_repo"], row["post_fork_commit_days"], row["lineage_checked_at"]),
                                     ("legit/tool", 3, "2026-01-01"))
                    self.assertFalse(row["vitality_stale"])
                    self.assertIn(name, cli.queue_targets(radar, self.rows(), {}, 1))
            self.readme = b"tool"
            self.invoke()
            self.assertIsNone(self.rows()[name]["lineage_error"])
            self.assertNotIn(name, cli.queue_targets(radar, self.rows(), {}, 1))

    def test_queue_priority_backfill_without_generation_and_daily_cap(self):
        day = self.output / self.today.isoformat()
        day.mkdir(parents=True)
        listing = day / "gitradar-repos-daily.txt"
        listing.write_text("[REPO] org/regular | score:90\n[REPO] org/mirror | score:89\n"
                           "  Description: Mirror of a project\n[REPO] org/toolbox | score:88\n"
                           "[REPO] org/settled | score:87\n[REPO] org/known | score:86\n")
        older = self.output / (self.today - timedelta(days=1)).isoformat()
        older.mkdir()
        (older / listing.name).write_text("[REPO] other/toolbox | score:70\n")
        radar = cli.load_radar(str(self.settings), "daily")
        marks = {"org/settled": {"verdict": "useful"}, "org/known": {"known": True}}
        self.assertEqual(list(cli.queue_targets(radar, {}, marks, 20)),
                         ["org/toolbox", "other/toolbox", "org/mirror", "org/regular"])
        self.invoke("--backfill-queue", "--dry-run")
        self.assertFalse(list(self.data.glob("signals*")))
        self.invoke("--backfill-queue", "--queue-limit", "2")
        self.assertEqual(set(self.rows()), {"org/toolbox", "other/toolbox"})
        before = {p: p.read_bytes() for p in self.data.iterdir()}
        self.invoke("--backfill-queue", "--dry-run")
        self.assertEqual(before, {p: p.read_bytes() for p in self.data.iterdir()})
        original = self.publish([{"full_name": "org/today"}])
        settings = json.loads(self.settings.read_text())
        settings["signals"]["queue_cap"] = 1
        self.settings.write_text(json.dumps(settings))
        self.invoke()
        self.assertEqual(set(self.rows()), {"org/toolbox", "other/toolbox", "org/mirror", "org/today"})
        for path, content in original.items():
            self.assertEqual(path.read_bytes(), content)

    def test_search_and_explicit_reference_share_one_hop_followup(self):
        self.publish([{"full_name": "copy/widget"}, {"full_name": "copy/other"}])
        requests = []

        def graphql(query):
            requests.append(query)
            upstream = dict(nameWithOwner="Source/Widget", databaseId=9, stargazerCount=10000,
                            createdAt="2018-01-01", description="Shared design")
            if "search(" in query:
                return {"data": {"s0": {"nodes": [upstream]}, "s1": {"nodes": []}}}
            result = {}
            for alias, owner, repo in re.findall(r'(r\d+): repository\(owner: "([^"]+)", name: "([^"]+)"\)', query):
                if "licenseInfo" not in query:
                    result[alias] = dict(upstream, nameWithOwner="Source/Second", databaseId=10)
                    continue
                name = f"{owner}/{repo}"
                result[alias] = dict(createdAt="2020-01-01", pushedAt=self.push, stargazerCount=10,
                                     nameWithOwner=name, databaseId={"copy/widget": 1, "copy/other": 2,
                                                                    "source/widget": 9}.get(name, 10),
                                     forkCount=1, isFork=owner == "source", isArchived=False, licenseInfo=None,
                                     defaultBranchRef={"name": "main", "target": {"oid": "abc123"}},
                                     parent={"nameWithOwner": "Root/Third"},
                                     description="mirror of Source/Second" if repo == "other" else "Shared design")
            return {"data": result}

        with (patch.object(cli.GitHub, "graphql", side_effect=graphql),
              patch.object(cli.signals.GraphQL, "histories", return_value={})):
            self.invoke("--top", "2")
        rows = self.rows()
        self.assertEqual(set(rows), {"copy/widget", "copy/other", "source/widget", "source/second"})
        with closing(sqlite3.connect(self.db)) as db:
            stored = db.execute("SELECT lineage_kind, canonical_repo FROM repo_signals WHERE repo_norm='copy/widget'")
            self.assertEqual(stored.fetchone(), ("shadow_clone", "source/widget"))
        self.assertEqual(rows["copy/widget"]["lineage_kind"], "shadow_clone")
        self.assertEqual(rows["copy/widget"]["canonical_repo"], "root/third")
        self.assertEqual(rows["copy/other"]["parent_repo"], "source/second")
        self.assertEqual(rows["source/second"]["lineage_kind"], "trivial_fork")
        self.assertEqual(sum("search(" in q for q in requests), 1)
        self.assertEqual(sum("licenseInfo" in q for q in requests), 2)
        self.assertTrue(any("second" in q and "licenseInfo" not in q for q in requests))

    def test_cached_path_evidence_wins_over_text_even_after_readme_error(self):
        self.publish([{"full_name": "a/b"}])
        self.description = "A tool for Windows users"
        self.paths = ["Package.swift", "gpio/driver.py"]
        self.invoke()
        self.assertEqual(self.rows()["a/b"]["platform_fit"], "macos-only")
        self.calls.clear()
        with patch.object(cli.signals, "practicality", side_effect=AssertionError):
            for readme in (self.readme, self.readme, 503):
                self.readme = readme
                self.invoke()
                row = self.rows()["a/b"]
                self.assertEqual((row["platform_fit"], row["buy_in"]), ("macos-only", "hardware"))
        self.assertFalse(any("/git/trees/" in path for path in self.calls))

    def test_cached_powershell_evidence_and_changed_inputs(self):
        self.publish([{"full_name": "a/b"}])
        self.description = "systemd"
        self.invoke()
        self.invoke()
        self.assertEqual(self.rows()["a/b"]["platform_fit"], "windows-ok")
        for key, value in [("readme", b"New pitch"), ("description", "Linux only"), ("topics", ["esp32"]),
                           ("topics", [])]:
            setattr(self, key, value)
            self.calls.clear()
            self.invoke()
            self.assertIn("/repos/a/b/git/trees/abc123?recursive=1", self.calls)
            row = self.rows()["a/b"]
            self.assertEqual(row["platform_fit"], "windows-ok")
            self.assertEqual(row["buy_in"], "hardware" if self.topics else "unknown")
        with closing(sqlite3.connect(self.db)) as db:
            db.execute("UPDATE repo_signals SET rubric_version='obsolete', platform_fit=NULL")
            db.commit()
        self.calls.clear()
        self.invoke()
        self.assertIn("/repos/a/b/git/trees/abc123?recursive=1", self.calls)
        self.assertEqual(self.rows()["a/b"]["platform_fit"], "windows-ok")

    def test_overview_failure_and_open_circuit_preserve_scores(self):
        self.stars = 2000
        self.publish([{"full_name": "a/b"}])
        self.invoke()
        before = self.rows()["a/b"]
        self.assertEqual(before["star_farm_penalty"], 25)
        self.assertIsNotNone(before["caution_flags_json"])
        for error in ("HTTP 502", "GraphQL circuit open"):
            with patch.object(cli.signals.GraphQL, "batch", return_value={"a/b": cli.FetchError(error)}):
                self.invoke()
            self.assertEqual(self.rows()["a/b"], dict(before, overview_error=error))

    def test_history_timeout_and_failed_tree_retain_measured_scores(self):
        self.stars = 2000
        self.publish([{"full_name": "a/b"}])
        self.invoke()
        before = self.rows()["a/b"]
        with patch.object(cli.signals.GraphQL, "histories", return_value={"a/b": cli.FetchError("timeout")}):
            self.invoke()
        history_failed = self.rows()["a/b"]
        self.assertEqual(history_failed["vitality_error"], "timeout")
        self.push = "2026-01-03T00:00:00Z"
        with patch.object(cli.GitHub, "tree", side_effect=cli.FetchError("unavailable")):
            self.invoke()
        tree_failed = self.rows()["a/b"]
        self.assertEqual(tree_failed["tree_error"], "unavailable")
        for row in (history_failed, tree_failed):
            for key in ("readiness_score", "star_farm_penalty", "caution_flags_json", "vitality_tier", "test_count"):
                self.assertEqual(row[key], before[key], key)

    def test_library_cap_prioritizes_unmeasured_then_oldest_then_failed(self):
        self.publish([])
        for name in ("a", "b", "c", "z"):
            (self.library / (name + ".md")).write_text(f"---\nrepo_full_name: Lib/{name}\n---\n")
        with closing(cli.signals.open_writer(self.db)) as db:
            db.executemany("INSERT INTO repo_signals (repo_norm, overview_error, vitality_checked_at) VALUES (?,?,?)",
                           [("lib/a", "HTTP 502", None), ("lib/b", None, "2020-01-01"),
                            ("lib/c", None, "2019-01-01")])
            db.commit()
        for name in ("z", "c", "b", "a"):
            self.calls.clear()
            self.invoke()
            self.assertIn(f"/repos/lib/{name}/readme?ref=abc123", self.calls)
            self.assertEqual(self.calls.count("/users/lib"), 1)

    def test_previous_is_loaded_through_writer_and_read_failure_aborts(self):
        self.publish([{"full_name": "a/b"}])
        self.invoke()
        before = self.rows()["a/b"]
        self.opener.open.reset_mock()

        def unavailable(db, **kwargs):
            self.assertEqual(db.execute("PRAGMA busy_timeout").fetchone()[0], 5000)
            raise sqlite3.OperationalError("locked")

        with (patch.object(cli.signals, "read_repo_signals_map", side_effect=AssertionError),
              patch.object(cli.signals, "load_previous", side_effect=unavailable)):
            self.assertEqual(cli.main(["enrich", "--settings", str(self.settings)]), 1)
        self.opener.open.assert_not_called()
        self.assertEqual(self.rows()["a/b"], before)

    def test_weekly_interruption_keeps_completed_repositories(self):
        self.publish([{"full_name": "a/b", "new_activity": True},
                      {"full_name": "a/c", "new_activity": True}], mode="weekly")
        with (patch.object(cli.GitHub, "readme", side_effect=["pitch", KeyboardInterrupt()]),
              self.assertRaises(KeyboardInterrupt)):
            self.invoke("--mode", "weekly")
        self.assertEqual(list(self.rows()), ["a/b"])
        self.assertEqual(list(cli.signals.read_latest_weekly_activity(self.db)), ["a/b"])
        self.invoke("--mode", "weekly")
        snapshot = cli.signals.read_latest_weekly_activity(self.db)
        self.assertEqual(set(snapshot), {"a/b", "a/c"})
        self.assertEqual(snapshot["a/b"]["activity_kind"], "new")

    def test_cached_tree_retries_only_missing_counters(self):
        self.publish([{"full_name": "a/b"}])
        self.invoke()
        for commits, contributors in ((None, 1), (3, None), (None, None)):
            with closing(sqlite3.connect(self.db)) as db:
                db.execute("UPDATE repo_signals SET commit_count=?, contributor_count=?", (commits, contributors))
                db.commit()
            self.calls.clear()
            self.invoke()
            self.assertEqual("/repos/a/b/commits?per_page=1" in self.calls, commits is None)
            self.assertEqual("/repos/a/b/contributors?per_page=1&anon=1" in self.calls, contributors is None)
            self.assertFalse(any("/git/trees/" in path for path in self.calls))
            row = self.rows()["a/b"]
            self.assertEqual((row["commit_count"], row["contributor_count"]), (3, 1))

    def test_push_survives_readme_failure_and_recovery(self):
        self.publish([{"full_name": "a/b"}])
        self.invoke()
        before = self.rows()["a/b"]
        self.push = "2026-01-03T00:00:00Z"
        self.readme = 503
        self.invoke()
        error = self.rows()["a/b"]
        self.assertEqual(error["pitch_error"], "HTTP 503")
        self.readme = b"Offline tool"
        self.invoke()
        recovered = self.rows()["a/b"]
        self.assertIsNone(recovered["pitch_error"])
        for row in (error, recovered):
            self.assertEqual(row["pushed_at"], self.push)
            self.assertEqual(row["activity_kind"], "minor_or_code_push")
            self.assertEqual(row["baseline_set_at"], before["baseline_set_at"])

    def test_configuration_errors_exit_two_before_network(self):
        self.publish([{"full_name": "a/b"}])
        stack = self.root / "stack.json"
        args = ["enrich", "--settings", str(self.settings)]
        stack.write_text('{"languages": {"python": "wrong"}}')
        self.assertEqual(cli.main(args), 2)
        stack.unlink()
        self.assertEqual(cli.main(args), 2)
        self.settings.write_text('{"signals": {"library_cap": -1}}')
        self.assertEqual(cli.main(args), 2)
        self.opener.open.assert_not_called()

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
        (self.library / "bad.md").write_text("---\nupstream_url: https://github.com.example.org/a/b\ntitle: a-c\n---\n")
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

    def test_watch_follows_renames_and_settlement_on_sibling_names(self):
        radar = cli.load_radar(str(self.settings), "weekly")
        radar.set_outcome_deferral("old/tool", {}, now="2026-01-01")
        moved = dict(lineage_kind="renamed_or_transferred", canonical_repo="new/tool")
        rows = {"old/tool": moved, "other/tool": moved, "new/tool": {"pushed_at": "2026-01-02"}}
        self.assertEqual(set(cli.select_targets(radar, [], rows, 0)[0]), {"new/tool"})
        with patch.object(cli.signals, "read_repo_signals_map", return_value=rows), patch("builtins.print") as output:
            cli.report_due(radar)
            output.assert_called_once_with("Due deferrals: 1 (new/tool)")
            output.reset_mock()
            radar.set_outcome_state("other/tool", "already-known", True)
            self.assertFalse(cli.select_targets(radar, [], rows, 0)[0])
            cli.report_due(radar)
            radar.set_outcome_state("other/tool", "already-known", False)
            radar.set_verdict("new/tool", "useful")
            cli.report_due(radar)
            output.assert_not_called()

    def test_watch_polling_and_due_summary_do_not_invent_weekly_activity(self):
        radar = cli.load_radar(str(self.settings), "daily")
        for name in ("a/b", "a/c", "a/d", "a/e", "a/f"):
            radar.set_outcome_deferral(name, {"baseline_pushed_at": "2025-12-30"}, now="2025-12-31")
        radar.set_verdict("a/e", "useful")
        radar.set_outcome_state("a/f", "already-known", True)
        previous = {"a/b": {"vitality_stale": False}, "a/c": {"vitality_stale": True}}
        self.assertEqual(set(cli.select_targets(radar, [], previous, 0)[0]), {"a/c"})
        self.assertEqual(set(cli.select_targets(radar, [], {}, 0)[0]), {"a/b"})
        self.assertFalse(cli.select_targets(radar, [], {}, 0, queue_limit=1)[0])
        radar.MODE = "weekly"
        rows = [{"full_name": "a/z", "new_activity": True}]
        selected, snapshot = cli.select_targets(radar, rows, previous, 0)
        self.assertEqual(set(selected), {"a/b", "a/c", "a/d", "a/z"})
        self.assertEqual(snapshot, {"a/z"})
        self.publish(rows, mode="weekly")
        with patch("builtins.print") as output:
            self.invoke("--mode", "weekly")
        output.assert_any_call("Due deferrals: 3 (a/b, a/c, a/d)")
        self.assertEqual(set(cli.signals.read_latest_weekly_activity(self.db)), {"a/z"})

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
