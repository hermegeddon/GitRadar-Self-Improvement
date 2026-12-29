"""Offline checks for private decomposition and trusted building blocks."""

import ast
import io
import json
import sqlite3
import struct
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from functools import partial
from pathlib import Path
from unittest.mock import Mock, patch

from test_gitradar import ROOT, load_module


dec = load_module("decompose", "scripts/gitradar_decompose.py")
# Use the production schema without importing the POSIX-only index CLI on Windows.
_index = ast.parse((ROOT / "scripts/gitradar-index.py").read_text(encoding="utf-8"))
SCHEMA = next(ast.literal_eval(node.value) for node in _index.body if isinstance(node, ast.Assign)
              and any(isinstance(t, ast.Name) and t.id == "SCHEMA" for t in node.targets))
ENABLED = {"decompose.enabled": True}


def capability(title, i=1, platform="any"):
    return {"id": f"cap-{i}", "title": title, "queries": [title], "required_platform": platform}


def plan(n=3):
    titles = ("ingest", "archive", "export", "share", "publish", "tag")
    return {"sub_capabilities": [capability(title, i) for i, title in enumerate(titles[:n], 1)]}


def completion(data):
    content = data if isinstance(data, str) else json.dumps(data)
    return io.BytesIO(json.dumps({"choices": [{"message": {"content": content}}]}).encode())


class DecomposerTests(unittest.TestCase):
    def test_private_note_labels_and_acronym_keys(self):
        self.assertNotIn("secret", dec._without_notes("**Notes:**\n\nsecret"))
        self.assertEqual(list(dec._texts({"HTTPNotes": "secret", "idea": "ok"})), ["ok"])

    def test_hyphenated_ideas_are_not_note_labels(self):
        for idea in ("Note-taking app with local search and sync", "Notes-first editor with markdown",
                     "My note-taking assistant", "Build X; note-taking and sync"):
            with self.subTest(idea=idea):
                self.assertEqual(dec._without_notes(idea), idea)
        for label in ("Notes - secret", "Notes -"):
            self.assertEqual(dec._without_notes(label), "")

    def test_setext_underlines_cannot_end_private_notes(self):
        for underline in ("---", "==="):
            with self.subTest(underline=underline):
                inline = f"Team wiki with search\n\nNotes: ask Bob\nPRIVATE-PAYROLL detail\n{underline}\nMust run locally"
                self.assertEqual(dec._without_notes(inline).strip(), "Team wiki with search")
                section = f"Team wiki\n\n## Notes\n\nsecret one\n{underline}\nsecret two\n\n## Goal\nPublic"
                public = dec._without_notes(section)
                self.assertIn("Team wiki", public)
                self.assertNotIn("secret", public)
                self.assertIn("## Goal\nPublic", public)

    def test_note_variants_remain_private_without_removing_other_fields(self):
        for label in ("### *Private notes*", "> Notes:", "1. Notes: secret", "Notes -",
                      "Notes\n---", "Notes\n===", "> 2) __Personal notes__:"):
            with self.subTest(label=label):
                text = dec._without_notes(label + "\nsecret\n## MVP\nkeep")
                self.assertNotIn("secret", text)
                self.assertIn("keep", text)
        self.assertNotIn("secret", dec._without_notes("Notes\n---\nsecret\n\nmore secret"))
        fields = {"HTTPnotes": "secret", "footnote": "first", "keynote": "second"}
        self.assertEqual(list(dec._texts(fields)), ["first", "second"])

    def test_path_segments_and_note_fields_stay_out_of_both_outputs(self):
        paths = [r"C:\Users\O'Brien\Secret Project\x.txt", "/home/user/Client, Inc/secret.md",
                 "/Users/user/Acme; merger/secret", "//fileserver/user/secret", "~user/secret",
                 r"~user\secret", "$HOME/secret/x", r"%USERPROFILE%\secret", "${HOME}/secret",
                 r"\\fileserver\secret", "file:///tmp/secret", "/mnt/secret"]
        for path in paths:
            with self.subTest(path=path):
                self.assertEqual(list(dec._texts(path)), ["[private path]"])
                caps = dec.deterministic_decompose(path)["sub_capabilities"]
                self.assertEqual(caps[0]["title"], "Application core workflow")
                self.assertNotIn("private path", str(caps))

        fields = ("private_notes", "user_note", "note:", "meta.Note.body", "user-notes", "Notes text",
                  "roots", "paths", "path", "local_installs", "cache_path", "cache_paths", "clone_dir",
                  "clone_dirs", "local_root", "local_roots")
        brief = dict.fromkeys(fields, "secret")
        brief["problem"] = "preserve"
        opener = Mock(return_value=completion(plan()))
        client = dec.Decomposer(ENABLED, opener=opener)
        client.decompose("scan", brief_sections=brief, phrases_hint=paths)
        content = json.loads(opener.call_args.args[0].data)["messages"][1]["content"]
        self.assertIn("preserve", content)
        self.assertNotIn("secret", content.lower())
        self.assertNotIn("secret", str(dec.deterministic_decompose("scan", brief_sections=brief)))

    def test_markdown_and_inline_notes_end_at_blank_or_heading(self):
        for note in ("- Notes: secret", "**Notes:** secret", "## Notes\nsecret",
                     "Notes:\n  secret\n  more", "scan; note: secret", "* __Note__: secret"):
            with self.subTest(note=note):
                text = next(dec._texts(note + "\nsecret\n## Notes\nsecret\n\nsecret two\n## MVP\nkeep"))
                self.assertNotIn("secret", text)
                self.assertNotIn("more", text)
                self.assertIn("keep", text)
                if note.startswith("scan"):
                    self.assertIn("scan", text)

    def test_blank_lines_after_note_headings_and_labels(self):
        cases = (("## Notes\n\nsecret", ""),
                 ("Notes:\n\n- secret\n\nkeep", "keep"),
                 ("## Notes\n\nsecret one\n\nsecret two\n\n## MVP\nkeep", "## MVP\nkeep"),
                 ("Notes: secret\n\nkeep", "keep"))
        for value, expected in cases:
            with self.subTest(value=value):
                self.assertEqual(next(dec._texts(value)).strip(), expected)

    def test_url_protection_stops_before_adjacent_private_paths(self):
        cases = ('["https://a.example","/home/alice/secret"]',
                 r'"https://a.example","C:\Users\alice\secret"',
                 "https://a.example,/home/alice/secret")
        for value in cases:
            with self.subTest(value=value):
                text = next(dec._texts(value))
                self.assertIn("https://a.example", text)
                self.assertIn("[private path]", text)
                self.assertNotIn("alice", text)
                self.assertNotIn("secret", text)
        url = "https://docs.python.org/3/library/sqlite3.html"
        self.assertEqual(next(dec._texts(url)), url)

    def test_prices_and_rates_are_not_home_paths(self):
        text = "Track $5/month plans and handle ~10/min requests"
        self.assertEqual(next(dec._texts(text)), text)
        for path in ("~alice.smith/secret", "~alice-b/secret", "$HOME/secret/x", r"$env:USERPROFILE\secret"):
            with self.subTest(path=path):
                self.assertEqual(next(dec._texts(path)), "[private path]")

    def test_camel_case_private_fields_are_skipped(self):
        fields = dict.fromkeys(("privateNotes", "userNote", "clonePath", "localInstalls"), "secret")
        fields["projectGoal"] = "keep"
        self.assertEqual(list(dec._texts(fields)), ["keep"])

    def test_preserve_public_urls_and_scrub_adjacent_paths(self):
        urls = "https://docs.python.org/3/library/sqlite3.html http://example.org/dev/run/"
        text = "/home/user/omit " + urls + " /mnt/omit"
        self.assertEqual(next(dec._texts(text)), "[private path] " + urls + " [private path]")
        self.assertEqual(next(dec._texts("Use " + urls + " to search")), "Use " + urls + " to search")

    def test_bound_nested_brief_in_both_modes(self):
        nested = "secret"
        for _ in range(5000):
            nested = [nested]
        self.assertEqual(list(dec._texts("keep", 12)), ["keep"])
        self.assertEqual(list(dec._texts(nested)), [])
        self.assertEqual(dec.deterministic_decompose("scan", brief_sections=nested),
                         dec.deterministic_decompose("scan"))
        opener = Mock(return_value=completion(plan()))
        result = dec.Decomposer(ENABLED, opener=opener).decompose("scan", brief_sections=nested)
        self.assertEqual(result["method"], "llm")
        self.assertNotIn(b"secret", opener.call_args.args[0].data)

    def test_reject_port_zero_even_for_remote_opt_in(self):
        opener = Mock()
        for endpoint in ("http://localhost:0", "https://example.org:0/chat"):
            self.assertFalse(dec.is_loopback_url(endpoint))
            settings = ENABLED | {"decompose.endpoint": endpoint, "decompose.allow_remote": True}
            self.assertEqual(dec.Decomposer(settings, opener=opener).decompose("scan")["method"],
                             "deterministic")
        opener.assert_not_called()

    def test_drip_feed_uses_total_deadline_and_stops_reading(self):
        clock = 0

        class Drip(io.BytesIO):
            def read1(self, size):
                nonlocal clock
                clock += 0.25
                return super().read1(1)

        stream = Drip(completion(plan()).getvalue())
        client = dec.Decomposer(ENABLED, opener=Mock(return_value=stream))
        with patch.object(dec.time, "monotonic", side_effect=lambda: clock):
            result = client.decompose("scan", timeout=1)
        self.assertEqual(clock, 1)
        self.assertTrue(stream.closed)
        self.assertEqual(result["reason"], "decompose timeout")

    def test_chunk_reader_caps_bytes(self):
        stream = io.BytesIO(b"x" * 100000)
        self.assertEqual(len(dec._read_body(stream, float("inf"))), 65537)
        self.assertEqual(stream.tell(), 65537)

    def test_loopback_requires_exact_host_and_no_credentials(self):
        for url in ("https://localhost", "http://127.0.0.1:8080/chat", "https://[::1]:443/"):
            self.assertTrue(dec.is_loopback_url(url), url)
        for url in ("http://localhost.example.org", "file://localhost", "http://@localhost",
                    "http://user:pass@127.0.0.1", "http://localhost@example.org", "http://[::1]extra",
                    "http://localhost:bad", "http://[::", "http://localhost\n", None):
            self.assertFalse(dec.is_loopback_url(url), url)

    def test_disabled_remote_and_no_budget_never_open(self):
        opener = Mock()
        self.assertEqual(dec.Decomposer({}, opener=opener).decompose("sync")["reason"], "decompose disabled")
        remote = ENABLED | {"decompose.endpoint": "https://example.org/chat"}
        for allow in (False, 1, "true"):
            client = dec.Decomposer(remote | {"decompose.allow_remote": allow}, opener=opener)
            self.assertEqual(client.decompose("sync")["reason"], "non-loopback endpoint refused")
        client = dec.Decomposer(remote | {"decompose.allow_remote": True}, opener=opener)
        self.assertEqual(client.decompose("sync", timeout=0)["method"], "deterministic")
        opener.assert_not_called()
        opener.return_value = completion(plan())
        self.assertEqual(client.decompose("sync")["method"], "llm")

    def test_proxy_free_and_no_redirect(self):
        with patch("urllib.request.getproxies", return_value={"http": "http://example.org"}) as proxies:
            opener = dec.Decomposer(ENABLED).opener.__self__
            proxies.assert_not_called()
        redirects = [h for h in opener.handlers if isinstance(h, urllib.request.HTTPRedirectHandler)]
        self.assertEqual(len(redirects), 1)
        req = urllib.request.Request("http://localhost")
        for code in (301, 302, 303, 307, 308):
            with self.assertRaises(urllib.error.HTTPError) as caught:
                redirects[0].redirect_request(req, None, code, "", {}, "https://example.org")
            caught.exception.close()

    def test_scrub_before_send_and_use_configured_request(self):
        opener = Mock(return_value=completion(plan()))
        settings = ENABLED | {"decompose.model": "sample", "decompose.api_key_env": "TEST_KEY",
                              "decompose.timeout": 6}
        client = dec.Decomposer(settings, {"TEST_KEY": "placeholder"}, opener)
        sections = {"problem": ["keep", {"notes": "omit", "Note": "omit", "mvp": "/mnt/omit"}],
                    "notes": ["omit"], "mvp": "file:///tmp/omit"}
        result = client.decompose("https://example.org\nNotes: omit\n/home/omit\n/Users/omit\n"
                                  + r"C:\Program Files\omit",
                                  brief_sections=sections, phrases_hint=[r"\\omit\share"], timeout=2)
        self.assertEqual(result["method"], "llm")
        request, = opener.call_args.args
        self.assertEqual(opener.call_args.kwargs["timeout"], 2)
        self.assertEqual(request.get_header("Authorization"), "Bearer placeholder")
        body = json.loads(request.data)
        self.assertNotIn("omit", str(body))
        self.assertNotIn("placeholder", str(body))
        self.assertIn("keep", str(body))
        self.assertIn("https://example.org", str(body))
        self.assertEqual(body["model"], "sample")
        self.assertEqual((body["temperature"], body["max_tokens"]), (0, 600))
        self.assertEqual(body["chat_template_kwargs"], {"enable_thinking": False})

    def test_schema_boundaries_and_trimming(self):
        for n in range(3, 6):
            response = plan(n)
            response["sub_capabilities"][0]["queries"] = [" ingest "]
            client = dec.Decomposer(ENABLED, opener=Mock(return_value=completion(response)))
            result = client.decompose("storage")
            self.assertEqual(result["sub_capabilities"], plan(n)["sub_capabilities"])
            self.assertEqual((result["method"], result["reason"]), ("llm", ""))
            self.assertEqual(result["constraints"]["platform"], "any")

    def test_malformed_output_falls_back_wholesale(self):
        invalid = ["not JSON", [], {}, plan(2), plan(6), plan() | {"constraints": {"platform": "bad"}}]
        for change in ({"id": "cap-2"}, {"title": "archive"}, {"title": "bad\ntext"},
                       {"title": "x" * 121}, {"title": "<img>"}, {"required_platform": "other"},
                       {"queries": ["<b>"]}, {"queries": [""]}, {"queries": "text"},
                       {"queries": ["a"] * 5}, {"notes": "x"}):
            response = plan()
            response["sub_capabilities"][0].update(change)
            invalid.append(response)
        for data in invalid:
            with self.subTest(data=data):
                client = dec.Decomposer(ENABLED, opener=Mock(return_value=completion(data)))
                result = client.decompose("sync")
                self.assertTrue(result["reason"])
                self.assertEqual(dict(result, reason=""), dec.deterministic_decompose("sync"))

    def test_transport_errors_do_not_expose_details(self):
        for error in (TimeoutError("private"), urllib.error.HTTPError("private", 503, "", {}, None)):
            result = dec.Decomposer(ENABLED, opener=Mock(side_effect=error)).decompose("sync")
            self.assertEqual(result["method"], "deterministic")
            self.assertNotIn("private", str(result))

    def test_clauses_hints_and_facets(self):
        result = dec.deterministic_decompose("Scan and index, scan; store\nshare",
                                             phrases_hint=["publish"], brief_sections={"notes": "omit"})
        self.assertEqual([c["title"] for c in result["sub_capabilities"]],
                         ["Scan", "index", "store", "share", "publish"])
        for idea in ("", "sync", "sync and sync", "a; b"):
            caps = dec.deterministic_decompose(idea)["sub_capabilities"]
            self.assertEqual(len({c["title"] for c in caps}), 3)
            self.assertTrue(all(c["queries"][0] for c in caps))


class HoldingsTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "index #1.sqlite"
        self.db = sqlite3.connect(self.path)
        self.addCleanup(self.db.close)
        self.db.executescript(SCHEMA)

    def add(self, key, body, library=True, vector=None):
        sources = ["library"] if library else ["discovery"]
        self.db.execute("INSERT INTO repos(full_name, display_name, description, sources) VALUES(?,?,?,?)",
                        (key, key, body, json.dumps(sources)))
        self.db.execute("INSERT INTO items_fts VALUES('repo',?,?,?)", (key, key, body))
        if vector:
            self.db.execute("INSERT INTO repo_vectors VALUES(?,?)", (key, struct.pack("<2f", *vector)))
        self.db.commit()

    def match(self, query="ingest", platform="any", **kwargs):
        return dec.match_trusted_building_blocks(
            [capability(query, platform=platform)], index_db_path=self.path, **kwargs)[0]

    def test_zero_bleed_before_limit_or_vector_fusion(self):
        for key in ("bad/ingest", "new/ingest", "lure/ingest", "old/ingest", "raw/ingest", "end/ingest"):
            self.add(key, "ingest " * 20, library=key != "raw/ingest", vector=(1, 0))
        self.add("good/tool", "ingest", vector=(0, 1))
        marks = {"bad/ingest": {"verdict": "irrelevant"}, "previous/name": "irrelevant",
                 "start/tool": "irrelevant", "good/tool::child": "irrelevant"}
        signals = {"previous/name": {"lineage_kind": "renamed_or_transferred", "canonical_repo": "New/Ingest"},
                   "lure/ingest": {"lineage_kind": "suspected_impersonator", "canonical_repo": "good/tool"},
                   "old/ingest": {"is_archived": 1}}
        aliases = {"start/tool": "middle/tool", "middle/tool": "end/ingest"}
        for embedder in (None, lambda text: [1, 0]):
            cap = self.match(marks=marks, signals_map=signals, aliases=aliases, embedder=embedder,
                             installs={"bad/ingest": "installed"}, limit_per_cap=10)
            self.assertEqual([m["full_name"] for m in cap["matches"]], ["good/tool"])
            self.assertEqual(cap["status"], "covered")

    def test_trust_and_provenance_with_inventory(self):
        for key in ("a/tool", "b/tool", "c/tool", "d/tool", "e/tool"):
            self.add(key, "ingest", library=key == "a/tool")
        installs = {"repos": {"c/tool": {"status": "installed"}, "d/tool": {"status": "cloned"},
                              "e/tool": {"status": "possible_overlap"}}}
        cap = self.match(installs=installs, marks={"b/tool": {"verdict": "useful", "note": "omit"}})
        self.assertNotIn("omit", str(cap))
        self.assertEqual({m["full_name"]: m["provenance_tier"] for m in cap["matches"]},
                         {"a/tool": "human_curated", "b/tool": "human_curated",
                          "c/tool": "upstream_fact", "d/tool": "upstream_fact"})

    def test_keep_both_rename_edges_and_propagate_quarantine(self):
        self.add("a/tool", "ingest")
        signals = {"a/tool": {"lineage_kind": "renamed_or_transferred", "canonical_repo": "c/tool"}}
        aliases = {"a/tool": "b/tool"}
        for rejected in ("b/tool", "c/tool"):
            result = self.match(signals_map=signals, aliases=aliases, marks={rejected: "irrelevant"})
            self.assertEqual(result["status"], "gap")
        signals["b/tool"] = {"lineage_kind": "suspected_impersonator"}
        self.assertEqual(self.match(signals_map=signals, aliases=aliases)["status"], "gap")

    def test_positive_integer_id_groups_renames_without_tainting_children(self):
        self.add("a/tool", "ingest")
        for repo_id in (True, 0, -1, "1", 1.0, None, 123):
            signals = dict.fromkeys(("a/tool", "b/tool"), {"github_repo_id": repo_id})
            result = self.match(signals_map=signals, marks={"b/tool": "irrelevant"})
            self.assertEqual(result["status"], "gap" if repo_id == 123 else "covered")
        signals["a/tool::child"] = {"github_repo_id": 123}
        self.assertEqual(self.match(signals_map=signals, marks={"a/tool::child": "irrelevant"})["status"],
                         "covered")

    def test_fork_alias_and_old_archive_do_not_taint_successor(self):
        self.add("new/tool", "ingest")
        aliases = {"Fork/tool": "new/tool", "old/tool": "new/tool"}
        signals = {"fork/tool": {"lineage_kind": "meaningful_fork"},
                   "old/tool": {"is_archived": 1}, "new/tool": {"is_archived": 0}}
        result = self.match(signals_map=signals, aliases=aliases, marks={"fork/tool": "irrelevant"})
        self.assertEqual(result["status"], "covered")
        self.add("old/tool", "ingest")
        self.add("first/tool", "ingest")
        aliases["first/tool"] = "old/tool"
        result = self.match(signals_map=signals, aliases=aliases)
        self.assertEqual({m["full_name"] for m in result["matches"]}, {"first/tool", "new/tool"})
        signals["old/tool"]["is_archived"] = 0
        signals["new/tool"]["is_archived"] = True
        self.assertEqual(self.match(signals_map=signals, aliases=aliases)["status"], "gap")

    def test_incomplete_evidence_and_nonpositive_limits(self):
        self.add("a/tool", "ingest")
        self.add("b/tool", "ingest", library=False)
        signals = {"a/tool": {"test_count": 0, "tree_truncated": 1}}
        installs = {"repos": None, "b/tool": "cloned"}
        result = self.match(signals_map=signals, installs=installs)
        self.assertEqual([m["conditions"] for m in result["matches"]], [[], []])
        signals["a/tool"].update(caution_flags=None, caution_flags_json='["no_license"]')
        self.assertEqual(self.match(signals_map=signals)["conditions"], ["no_license"])
        for limit in (0, -1):
            self.assertEqual(self.match(installs=installs, limit_per_cap=limit)["matches"], [])

    def test_keyword_only_and_forwarded_eligibility_context(self):
        self.add("a/tool", "ingest")
        marks = {"a/tool": "useful"}
        for fn in (lambda *, key: key == "a/tool", lambda *, target: target == "a/tool",
                   lambda key, **kw: kw["marks"] == marks and kw["signals_map"] == {},
                   partial(lambda key, *, marks: marks == {}, marks={})):
            self.assertEqual(self.match(eligible_fn=fn, marks=marks)["status"], "covered")

    def test_build_shared_evidence_once_per_match_call(self):
        self.add("a/tool", "ingest")
        self.add("b/tool", "ingest")
        seen = []

        def make_evidence(*, marks, signals_map, aliases):
            self.assertEqual((marks, signals_map, aliases), ({}, {}, {}))
            return object()

        def eligible(key, *, evidence, marks, signals_map):
            seen.append(evidence)
            return key == "b/tool"

        with patch.object(sys.modules[__name__], "make_evidence", make_evidence, create=True):
            for _ in range(2):
                cap = self.match(eligible_fn=eligible, aliases={})
                self.assertEqual([m["full_name"] for m in cap["matches"]], ["b/tool"])
        self.assertEqual(len(seen), 4)
        self.assertIs(seen[0], seen[1])
        self.assertIsNot(seen[0], seen[2])
        self.assertIs(seen[2], seen[3])

    def test_weak_cosine_does_not_promote_incidental_words(self):
        self.add("chef/recipes", "recipe manager export", vector=(0.3, 0.953939))
        title = "Encrypted ledger export"
        result = self.match(title, embedder=lambda text: [1, 0])
        self.assertEqual(result, self.match(title))
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["conditions"], ["weak match"])

    def test_generic_query_cannot_cover_a_specific_title(self):
        self.add("chef/recipes", "recipe manager export")
        cap = capability("Encrypted blockchain ledger export")
        cap["queries"] = ["encrypted blockchain ledger", "export"]
        result, = dec.match_trusted_building_blocks([cap], index_db_path=self.path)
        self.assertEqual(result["status"], "partial")
        self.assertLess(result["matches"][0]["score"], 0.45)
        self.assertEqual(result["conditions"], ["weak match"])

    def test_key_predicate_and_shared_predicate(self):
        self.add("a/tool", "ingest")
        self.assertEqual(self.match(eligible_fn=lambda key: False)["status"], "gap")

        def eligible(key, *, marks, signals_map, aliases):
            return marks[key]["verdict"] == "useful" and not signals_map and aliases == {}

        cap = self.match(eligible_fn=eligible, marks={"a/tool": {"verdict": "useful"}}, aliases={})
        self.assertEqual(cap["status"], "covered")

    def test_adoption_caveats_and_weak_lexical_match(self):
        self.add("a/tool", "ingest")
        base = {"platform_fit": "windows-ok", "buy_in": "self-contained", "license_spdx": "MIT"}
        for change, reason in (({"platform_fit": "macos-only"}, "macos-only"),
                               ({"platform_fit": None}, "unknown"), ({"buy_in": "paid-api"}, "paid-api"),
                               ({"buy_in": "hardware"}, "hardware"), ({"buy_in": "external-service"}, "external-service"),
                               ({"caution_flags_json": '["no_license"]'}, "no_license"),
                               ({"test_count": 0}, "no_tests_detected"), ({"vitality_tier": "one-burst"}, "one-burst")):
            with self.subTest(change=change):
                cap = self.match(platform="windows-ok", signals_map={"a/tool": base | change})
                self.assertEqual(cap["status"], "partial")
                self.assertIn(reason, str(cap["conditions"]))
        self.assertEqual(self.match("ingest unrelated words")["status"], "partial")
        self.assertEqual(self.match('""" * : ()')["status"], "gap")

    def test_viable_alternative_survives_limit(self):
        self.add("a/ingest", "ingest ingest")
        self.add("b/tool", "ingest")
        cap = self.match(signals_map={"a/ingest": {"buy_in": "hardware"}}, limit_per_cap=1)
        self.assertEqual(cap["status"], "covered")
        self.assertEqual(cap["matches"][0]["full_name"], "b/tool")

    def test_vector_boost_and_budget_degradation(self):
        self.add("a/tool", "ingest", vector=(0, 10))
        self.add("b/tool", "ingest", vector=(3, 0))
        self.add("c/tool", "synonym", vector=(4, 1))
        baseline = self.match()
        self.assertEqual(len(baseline["matches"]), 2)
        calls = []

        class Embedder:
            def encode_query(self, text, timeout=None):
                calls.append(timeout)
                return [2, 0]

        result = self.match(embedder=Embedder(), deadline_left=lambda: 2)
        self.assertEqual([m["full_name"] for m in result["matches"]], ["b/tool", "c/tool", "a/tool"])
        self.assertEqual(result["matches"][0]["score"], 1)
        self.assertEqual(self.match(embedder=Embedder(), deadline_left=lambda: 0), baseline)
        self.assertEqual(calls, [2])
        self.assertEqual(self.match(embedder=lambda text: 1 / 0), baseline)
        self.assertEqual(self.match(embedder=lambda text: [1, 2, 3]), baseline)

        def expire(text):
            nonlocal remaining
            remaining = 0
            return [1, 0]

        remaining = 1
        self.assertEqual(self.match(embedder=expire, deadline_left=lambda: remaining), baseline)

    def test_stale_vectors_and_note_rows_cannot_create_coverage(self):
        self.add("a/tool", "unrelated", vector=(1, 0))
        self.db.execute("INSERT INTO items_fts VALUES('note','a/tool','ingest','ingest')")
        self.db.execute("INSERT INTO meta VALUES('embed_model','old')")
        self.db.commit()
        embedder = Mock()
        embedder.describe.return_value = {"model": "new"}
        embedder.encode_query.return_value = [1, 0]
        self.assertEqual(self.match(embedder=embedder)["status"], "gap")
        embedder.encode_query.assert_not_called()

    def test_summary_global_constraints_and_missing_index(self):
        self.add("a/tool", "ingest")
        self.add("b/tool", "archive")
        response = plan() | {"constraints": {"platform": "windows-ok"}}
        before = self.path.read_bytes()
        result = dec.decompose_idea("storage", settings=ENABLED, index_db_path=self.path,
                                    opener=Mock(return_value=completion(response)),
                                    signals_map={"a/tool": {"platform_fit": "windows-ok"}})
        self.assertEqual(result["summary"], {"total": 3, "covered": 1, "partial": 1, "gaps": 1})
        self.assertEqual(result["uncovered_gaps"][0]["title"], "export")
        self.assertTrue(result["uncovered_gaps"][0]["reason"])
        self.assertEqual(self.path.read_bytes(), before)
        missing = self.path.with_suffix(".missing")
        result = dec.decompose_idea("storage", settings={}, index_db_path=missing)
        self.assertEqual(result["summary"]["gaps"], 3)
        self.assertFalse(missing.exists())

    def test_markdown_keeps_untrusted_content_inline(self):
        attack = "\n## forged\n<script> [click](javascript:alert(1))"
        self.add("a/tool", "ingest " + attack)
        cap = self.match(signals_map={"a/tool": {"caution_flags": [attack]}})
        cap["title"] = attack
        cap["matches"][0]["link"] = "https://github.com/a/tool)" + attack
        markdown = dec.render_decomposition_markdown({"sub_capabilities": [cap]})
        self.assertTrue(markdown.startswith("## Building blocks & coverage gaps\n"))
        self.assertIn("forged", markdown)
        for unsafe in ("## forged", "<", "[click]", "](", "https://"):
            self.assertNotIn(unsafe, markdown)

    def test_block_gfm_autolinks_controls_and_dot_segments(self):
        controls = "\x1b\x07\x08\x00\u202e\u200b\ue000"
        self.add("a/tool", "ingest https://evil.example WWW.evil.example me@evil.example " + controls)
        cap = self.match()
        markdown = dec.render_decomposition_markdown({"sub_capabilities": [cap]})
        self.assertIn("[a/tool](https://github.com/a/tool)", markdown)
        self.assertIn("https&#58;//evil.example", markdown)
        self.assertIn("WWW&#46;evil.example", markdown)
        self.assertIn("me at evil.example", markdown)
        self.assertFalse(set(controls).intersection(markdown))
        for name in ("../tool", "a/..", "./tool", "a/."):
            cap["matches"][0].update(full_name=name, link=f"https://github.com/{name}")
            self.assertNotIn("](", dec.render_decomposition_markdown({"sub_capabilities": [cap]}))
