import importlib.util
import io
import json
import os
import random
import sqlite3
import struct
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from contextlib import closing, redirect_stderr
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))
import gitradar_map as landscape

CLI = SCRIPTS / "gitradar-map.py"
SPEC = importlib.util.spec_from_file_location("map_cli", CLI)
cli = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(cli)
LOCAL = "http://127.0.0.1:8092/v1/embeddings"


def database(path, count=4):
    rng = random.Random(42)
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
            CREATE TABLE repos(full_name PRIMARY KEY, display_name, description, topics, stars, language,
                               sources, library_pages);
            CREATE TABLE meta(name PRIMARY KEY, value);
            INSERT INTO meta VALUES ('embed_model','local'), ('embed_revision','v1'), ('embed_dim','5');
            CREATE TABLE repo_hashes(key PRIMARY KEY, hash);
            CREATE TABLE repo_vectors(key PRIMARY KEY, vector);
        """)
        for i in reversed(range(count)):
            key = f"org/r{i}"
            db.execute("INSERT INTO repos VALUES (?,?,?,?,?,?,?,?)",
                       (key, key.upper(), "Maps /tmp/hidden", "satellite", i, "Go", '["library"]', "[]"))
            db.execute("INSERT INTO repo_hashes VALUES (?,?)", (key, str(i)))
            blob = struct.pack("<5f", *(rng.random() for _ in range(5)))
            db.execute("INSERT INTO repo_vectors VALUES (?,?)", (key, blob))
        db.commit()


class MapTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.index = self.folder / "index.db"
        self.vectors = self.folder / "vectors.db"
        self.config = self.folder / "settings.json"
        self.config.write_text(json.dumps({"paths": {"data_dir": str(self.folder)},
                                           "index": {"db_path": str(self.index)}}))
        database(self.index)

    def change(self, query, *values):
        with closing(sqlite3.connect(self.index)) as db:
            db.execute(query, values)
            db.commit()

    def test_settings(self):
        with patch.object(sys, "argv", ["map"]):
            radar = cli._load("discover")
        keys = {k for k in radar.SETTING_SPECS if k.startswith(("map.", "dreaming."))}
        self.assertEqual(len(keys), 17)
        self.assertTrue({"map.embed_endpoint", "map.embed_api_key_env", "dreaming.endpoint",
                         "dreaming.api_key_env"} <= radar.SECRET_SHAPED)
        example = json.loads((ROOT / "config/settings.example.json").read_bytes())
        for key in keys:
            section, field = key.split(".")
            self.assertEqual(radar.SETTING_SPECS[key].default, example[section][field])
        for value in (.79, 1, True, "0.90"):
            self.assertFalse(radar._is_similarity_float(value))
        for value in (.8, .99):
            self.assertTrue(radar._is_similarity_float(value))
        for value in (None, "", "folder"):
            self.assertTrue(radar._is_optional_path(value))

    def test_canonical_preference_and_fingerprint(self):
        initial = landscape.load_map_corpus(self.index)
        signals = {"org/r0": dict(lineage_kind="trivial_fork", canonical_repo="org/r1"),
                   "org/r2": dict(lineage_kind="shadow_clone", canonical_repo="org/r0")}
        corpus = landscape.load_map_corpus(self.index, signals_map=signals)
        self.assertEqual(corpus["collapsed_aliases"], 2)
        self.assertEqual(corpus["blobs"][0], initial["blobs"][1])
        self.assertEqual(corpus["items"][0]["display_name"], "ORG/R1")
        self.change("UPDATE repos SET description='new'")
        self.assertEqual(initial["fingerprint"], landscape.load_map_corpus(self.index)["fingerprint"])
        self.change("UPDATE repo_vectors SET vector=? WHERE key='org/r1'", initial["blobs"][0])
        self.assertNotEqual(initial["fingerprint"], landscape.load_map_corpus(self.index)["fingerprint"])
        database(self.vectors)
        self.change("DELETE FROM repos WHERE full_name='org/r0'")
        fallback = landscape.load_map_corpus(self.index, vectors_db_path=self.vectors)
        self.assertEqual(fallback["items"][0]["display_name"], "ORG/R0")
        self.assertEqual(fallback["items"][1]["description"], "new")

    def test_invalid_vectors(self):
        for bad in (b"x", bytes(20), bytes(8), struct.pack("<5f", float("nan"), 1, 1, 1, 1)):
            self.change("UPDATE repo_vectors SET vector=?", bad)
            with self.assertRaises(landscape.MapError):
                landscape.load_map_corpus(self.index)

    def test_disclosure_without_model_fragments(self):
        text = "generated by GPT-4o written with GitHub Copilot"
        self.assertEqual(landscape.clean_label_text("o/r", text, []), "")

    def test_labels(self):
        text = landscape.clean_label_text("org/official-mcp", "This plugin <b>weather</b> https://bad.invalid "
                                          "built with Claude", ["satellite", "python"])
        self.assertEqual(text, "weather satellite")

    def test_label_keeps_technology_after_built_with(self):
        text = landscape.clean_label_text("org/ui", "Dashboard built with React for monitoring kubernetes clusters", [])
        self.assertTrue({"react", "monitoring", "kubernetes", "clusters"} <= set(text.split()))
        self.assertNotIn("copilot", landscape.clean_label_text("o/dashboard", "generated by Copilot", []))

    def test_package_guidance(self):
        self.assertIn("numba>=0.61", landscape.GROUPING_PACKAGES)

    def test_embedding_reuse_and_guard(self):
        requests = []

        def post(req, timeout):
            inputs = json.loads(req.data)["input"]
            requests.append(inputs)
            data = [dict(index=i, embedding=[1, i]) for i in reversed(range(len(inputs)))]
            return io.BytesIO(json.dumps(dict(data=data)).encode())

        def embed(endpoint=LOCAL, **kwargs):
            return landscape.embed_offline_vectors(self.index, self.vectors, endpoint=endpoint, model="offline",
                                                   opener=post, batch_size=2, **kwargs)

        with self.assertRaises(landscape.MapError):
            embed("https://example.org/")
        with self.assertRaises(urllib.error.HTTPError) as redirect:
            landscape._NoRedirect().redirect_request(Mock(), None, 302, "", {}, LOCAL)
        redirect.exception.close()
        self.assertEqual(embed()["embedded"], 4)
        self.assertNotIn("hidden", str(requests))
        self.assertEqual(embed()["reused"], 4)
        self.change("UPDATE repo_hashes SET hash='changed' WHERE key='org/r0'")
        self.assertEqual(embed()["reused"], 3)
        self.assertEqual(list(map(len, requests)), [2, 2, 1])
        self.assertEqual(landscape.load_map_corpus(None, vectors_db_path=self.vectors)["dim"], 2)
        before = self.vectors.read_bytes()
        with patch.object(landscape.os, "replace", side_effect=OSError), self.assertRaises(OSError):
            embed(force=True)
        self.assertEqual(self.vectors.read_bytes(), before)

    def test_socket_embedding(self):
        for endpoint in ("unix:///tmp/test.sock", "/tmp/test.sock"):
            adapter = Mock()
            adapter.encode.return_value = [1, 2]
            with patch.object(landscape, "_socket_embedder", return_value=(adapter, (OSError,))):
                landscape.embed_offline_vectors(self.index, self.vectors, endpoint=endpoint, model="x", force=True)
                self.assertEqual(adapter.encode.call_count, 4)

    def test_unavailable_socket(self):
        with patch.dict(sys.modules, {"socket": Mock(spec=[])}):
            with self.assertRaisesRegex(landscape.MapError, "Unix domain sockets are not supported"):
                landscape._socket_embedder("/tmp/test.sock", "model", 30)

    def test_posix_socket_on_windows(self):
        with patch.object(os.path, "isabs", return_value=False):
            self.assertTrue(landscape.is_socket_endpoint("/tmp/test.sock"))
            self.assertFalse(landscape.is_socket_endpoint("relative/test.sock"))

    def test_revision_reuse_and_failed_refresh(self):
        def embed(revision, opener):
            return landscape.embed_offline_vectors(self.index, self.vectors, endpoint=LOCAL, model="m",
                                                   revision=revision, opener=opener)

        def reply(value):
            return io.BytesIO(json.dumps(dict(data=[dict(embedding=[value, 1])] * 4)).encode())

        embed("rev-1", Mock(return_value=reply(1)))
        self.assertEqual(embed("rev-1", Mock(side_effect=AssertionError))["reused"], 4)
        with self.assertRaises(TimeoutError):
            embed("rev-2", Mock(side_effect=TimeoutError))
        self.assertEqual(landscape.load_map_corpus(self.vectors)["meta"]["embed_revision"], "rev-1")
        self.assertEqual(embed("rev-2", Mock(return_value=reply(2)))["reused"], 0)
        result = landscape.load_map_corpus(self.vectors)
        self.assertEqual(result["meta"]["embed_revision"], "rev-2")
        self.assertEqual(struct.unpack("<2f", result["blobs"][0]), (2, 1))

    def test_cli_revision_defaults(self):
        with patch.object(sys, "argv", ["map"]):
            radar = cli._load("discover")
        radar.SETTINGS["meaning.revision"] = "local"
        for endpoint, flags, expected in (("/tmp/test.sock", [], "local"), (LOCAL, [], ""),
                                          ("unix:///tmp/test.sock", ["--revision", "manual"], "manual")):
            args = cli._arguments(["embed", "--endpoint", endpoint, *flags])
            with patch.object(landscape, "embed_offline_vectors") as embed:
                cli._run(args, radar)
            self.assertEqual(embed.call_args.kwargs["revision"], expected)

    def test_invalid_batch_preserves_store_and_index(self):
        database(self.vectors)
        before = self.vectors.read_bytes()
        with self.assertRaises(landscape.MapError):
            landscape.embed_offline_vectors(self.index, self.index, endpoint=LOCAL, model="x")
        with self.assertRaises(landscape.MapError):
            landscape.embed_offline_vectors(self.index, self.vectors, endpoint=LOCAL, model="x",
                                             opener=Mock(return_value=io.BytesIO(b'{"data":[]}')))
        self.assertEqual(self.vectors.read_bytes(), before)

    def test_region_names(self):
        levels = [dict(count=8, groups=[dict(id=i, medoid="o/a", anchors=["o/a", "o/b"], words=["maps"])
                                       for i in range(2)])]
        record = dict(id="first", name="A", level_count=8, medoid_repo="o/old",
                      anchor_repos=["o/old", "o/b", "o/c", "o/d"], auto_words=["maps"])
        weak = dict(record, id="weak", medoid_repo="o/c")
        large = dict(weak, id="large", anchor_repos=record["anchor_repos"] + ["o/e"])
        result = landscape.match_custom_region_names(levels, [weak, large, record], aliases={"o/old": "o/a"})
        self.assertEqual([g["custom_id"] for g in result[0]["groups"]], ["first", "large"])
        self.assertNotIn("custom_name", levels[0]["groups"][0])
        self.assertEqual(landscape.match_custom_region_names(levels, [weak, large]), levels)

    def test_neighbors_and_shelves(self):
        points = [dict(n=f"o/{name}", nb=[[0, .95]]) for name in "abcdefghij"]
        points[0]["nb"] = [[1, .98], [2, .97], [3, .96], [4, .95]]
        signals = {"o/b": dict(lineage_kind="suspected_impersonator"), "o/f": dict(is_archived=1)}
        aliases = {"o/c": "o/a", "old/d": "o/d"}
        rows = landscape.top_neighbors_for(["O/A"], points, signals_map=signals, aliases=aliases)
        self.assertEqual([r["name"] for r in rows["o/a"]], ["o/d", "o/e"])
        marks = {"o/a": dict(verdict="useful"), "o/e": dict(verdict="irrelevant"), "o/h": dict(tried=True)}
        shelves = landscape.compute_shelves(points, marks=marks, signals_map=signals, aliases=aliases,
                                             library_repos={"o/g"}, comparisons=[dict(repos=["old/d", "o/a"])])
        self.assertEqual(len(shelves["beside_useful"]), 2)
        self.assertTrue(all(r["repo"] in {"o/d", "o/i", "o/j"} for r in shelves["beside_useful"]))
        self.assertEqual([r["b"] for r in shelves["near_twins"] if r["compared"]], ["o/d"])
        self.assertNotIn("o/b", str(shelves))
        signals["o/a"] = dict(is_archived=1)
        self.assertFalse(landscape.compute_shelves(points, marks=marks, signals_map=signals)["beside_useful"])

    def test_reverse_edges_twins_and_deferrals(self):
        points = [dict(n=f"o/{name}", nb=[]) for name in "abcde"]
        points[0]["nb"] = [[1, .83], [2, .99]]
        points[1]["nb"] = [[4, .79]]
        marks = {"o/a": dict(verdict="useful"), "o/e": dict(verdict="useful"),
                 "o/c": dict(deferral={"until": "later"})}
        files = dict(data=points, meta=dict(twins=[[0, 3, .94]]))
        rows = landscape.compute_shelves(files, marks=marks)["beside_useful"]
        self.assertEqual([(r["repo"], r["anchor"]) for r in rows], [("o/d", "o/a"), ("o/b", "o/a")])

    def test_deferred_candidate_is_not_unmarked(self):
        points = [dict(n="o/a"), dict(n="o/b", nb=[[0, .91]])]
        marks = {"o/a": dict(verdict="useful"), "o/b": dict(deferral={"until": "later"})}
        self.assertFalse(landscape.compute_shelves(points, marks=marks)["beside_useful"])

    def test_score_truncation(self):
        self.assertEqual(landscape._floor4(.89996), .8999)
        self.assertEqual(landscape._floor4(-.89996), -.8999)

    def artifacts(self, signals=None):
        fp = landscape.load_map_corpus(self.index, signals_map=signals)["fingerprint"]
        meta = dict(fingerprint=fp, schema_version=landscape.MAP_SCHEMA_VERSION, repo_count=4, twin_threshold=.9)
        data = [dict(n=f"org/r{i}", g=[i % 2], nb=[], src=["library"]) for i in range(4)]
        groups = [dict(count=2, groups=[dict(id=i, words=["maps"]) for i in range(2)])]
        for name, doc in (("meta", meta), ("data", data), ("groups", groups)):
            landscape._write_json(self.folder / "map" / f"map-{name}.json", doc)
        return meta

    def test_skip_rejects_incomplete_artifacts(self):
        folder = self.folder / "map"
        meta = self.artifacts()
        for name, value in (("data", []), ("data", [{}]), ("groups", []), ("groups", [dict(groups=[])]),
                            ("groups", [None]), ("meta", dict(meta, schema_version=0)),
                            ("meta", dict(meta, repo_count=1)), ("meta", dict(meta, twin_threshold=.91))):
            with self.subTest(name=name, value=value):
                self.artifacts()
                landscape._write_json(folder / f"map-{name}.json", value)
                with patch.object(landscape, "grouping_packages_available", return_value=False), \
                        self.assertRaises(landscape.MissingPackages):
                    landscape.build_landscape_map(self.index, folder, skip_unchanged=True)

    def test_skip_avoids_corpus_load_and_validates_changed_vectors(self):
        folder = self.folder / "map"
        signals = {"org/r0": dict(lineage_kind="shadow_clone", canonical_repo="org/r4")}
        self.artifacts(signals)
        with patch.object(landscape, "_repos", side_effect=AssertionError), \
                patch.object(landscape, "_validate", side_effect=AssertionError):
            result = landscape.build_landscape_map(self.index, folder, skip_unchanged=True, signals_map=signals)
        self.assertTrue(result["skipped"])
        self.change("UPDATE repo_vectors SET vector=?", bytes(20))
        with self.assertRaises(landscape.MapError):
            landscape.build_landscape_map(self.index, folder, skip_unchanged=True, signals_map=signals)

    def test_malformed_studio_state(self):
        self.artifacts()
        for state in ([1], {"comparisons": 1, "dismissed_dreams": 1}):
            (self.folder / "studio-state.json").write_text(json.dumps(state))
            for command in ("dream", "shelves"):
                with self.subTest(command=command, state=state):
                    result = subprocess.run([sys.executable, str(CLI), command, "--settings", str(self.config), "--json"],
                                            env=dict(os.environ, DRY_RUN="0"), capture_output=True, text=True)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIsInstance(json.loads(result.stdout), dict)

    def test_dry_run_formats(self):
        for flags, expected in (([], "[DRY_RUN] map command skipped"),
                                (["--json"], json.dumps({"dry_run": True, "skipped": True}))):
            with self.subTest(flags=flags):
                result = subprocess.check_output([sys.executable, str(CLI), "build", *flags],
                                                 env=dict(os.environ, DRY_RUN="1"), text=True)
                self.assertEqual(result.strip(), expected)

    def test_cli(self):
        def run(*args, dry="0"):
            return subprocess.check_output([sys.executable, str(CLI), "build", "--settings", str(self.config),
                                            "--json", *args], env=dict(os.environ, DRY_RUN=dry), text=True)
        self.assertEqual(len(run(dry="1").splitlines()), 1)
        self.assertTrue(json.loads(run("--if-enabled"))["skipped"])
        folder = self.folder / "map"
        self.artifacts()
        self.assertTrue(json.loads(run("--skip-unchanged", "--python", sys.executable))["skipped"])
        (folder / "map-data.json").write_text("{")
        argv = [str(CLI), "build", "--settings", str(self.config), "--python", sys.executable, "--skip-unchanged"]
        with patch.object(sys, "argv", argv), patch.object(landscape, "grouping_packages_available", return_value=False), \
                patch.object(subprocess, "run") as reexec, patch.dict(os.environ, DRY_RUN="0", GITRADAR_MAP_REEXEC="0"):
            reexec.return_value.returncode = 7
            self.assertEqual(cli.main(), 7)
            self.assertEqual(reexec.call_args.kwargs["env"]["GITRADAR_MAP_REEXEC"], "1")
            os.environ["GITRADAR_MAP_REEXEC"] = "1"
            with redirect_stderr(io.StringIO()):
                self.assertEqual(cli.main(), 1)
            reexec.assert_called_once()

    def test_bundle_twins_and_renamed_rejection(self):
        points = [dict(n=f"o/{key}", nb=[]) for key in "abcd"]
        points[1]["nb"] = [[0, .8]]
        files = dict(data=points, meta=dict(twins=[[0, 1, .96], [0, 2, .94], [1, 3, .93]]))
        marks = {"o/a": dict(verdict="useful"), "old/a": dict(verdict="irrelevant")}
        shelves = landscape.compute_shelves(files, marks=marks, aliases={"old/a": "o/a"},
                                             library_repos={"o/a", "o/c"})
        self.assertFalse(shelves["beside_useful"])
        self.assertEqual([pair["kind"] for pair in shelves["near_twins"]],
                         ["one_known", "both_in_library", "unmarked_pair"])

    @unittest.skipUnless(landscape.grouping_packages_available(), "optional map packages unavailable")
    def test_exact_level_boundaries_and_stored_scores(self):
        for n in (4, 5, 6, 7, 8, 16):
            with self.subTest(n=n):
                path = self.folder / f"vectors{n}.db"
                database(path, n)
                with closing(sqlite3.connect(path)) as db:
                    for key, x, y in (("org/r0", 1, 0), ("org/r1", .89996, (1 - .89996 ** 2) ** .5)):
                        db.execute("UPDATE repo_vectors SET vector=? WHERE key=?", (struct.pack("<5f", x, y, 0, 0, 0), key))
                    db.commit()
                landscape.build_landscape_map(path, self.folder, twin_threshold=.85)
                files = landscape.read_map_artifacts(self.folder)
                self.assertEqual(files["groups"][-1]["count"], n if n >= 8 else n - 1)
                self.assertEqual(dict(files["data"][0]["nb"])[1], .8999)
                self.assertIn([0, 1, .8999], files["meta"]["twins"])
                twins = landscape.compute_shelves(files, marks={}, twin_threshold=.9)["near_twins"]
                self.assertFalse(any((row["i"], row["j"]) == (0, 1) for row in twins))

    @unittest.skipUnless(landscape.grouping_packages_available(), "optional map packages unavailable")
    def test_real_build(self):
        import numpy as np

        database(self.vectors, 19)
        landscape.build_landscape_map(self.index, self.folder, vectors_db_path=self.vectors)
        files = landscape.read_map_artifacts(self.folder)
        self.assertEqual(files["meta"]["repo_count"], 19)
        self.assertEqual(len(files["groups"][0]["region_sims"]), 28)
        corpus = landscape.load_map_corpus(self.index, vectors_db_path=self.vectors)
        vectors = np.array([struct.unpack("<5f", blob) for blob in corpus["blobs"]])
        vectors /= np.linalg.norm(vectors, axis=1)[:, None]
        scores = vectors @ vectors.T
        twins = {(i, j) for i in range(19) for j in range(i + 1, 19) if scores[i, j] >= .9}
        self.assertEqual(twins, {(i, j) for i, j, _ in files["meta"]["twins"]})
        for i, point in enumerate(files["data"]):
            self.assertEqual(len(point["nb"]), 8)
            self.assertEqual([j for j, _ in point["nb"]], np.argsort(-scores[i])[1:9].tolist())
            self.assertTrue(-.03 <= point["x"] <= 1.03)
            self.assertEqual(len(point["g"]), 2)
        for position, level in enumerate(files["groups"]):
            for group in level["groups"]:
                self.assertEqual(group["anchors"][0], group["medoid"])
                members = [i for i, p in enumerate(files["data"]) if p["g"][position] == group["id"]]
                pairs = [scores[i, j] for i in members for j in members if i != j]
                self.assertAlmostEqual(group["cohesion"], sum(pairs) / max(1, len(pairs)), delta=1e-5)


if __name__ == "__main__":
    unittest.main()
