"""Deterministic coverage for the practice runner and comparison gate."""

import contextlib
import copy
import importlib.util
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

BENCH = Path(__file__).resolve().parents[1] / "bench"


def module(name):
    spec = importlib.util.spec_from_file_location(name, BENCH / (name + ".py"))
    loaded = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(loaded)
    return loaded


gate = module("eval_gate")
runner = module("practice_run")


class GateTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.ideas = gate.load(gate.PRACTICE / "ideas.json")["ideas"]
        self.canaries = gate.load(gate.PRACTICE / "canaries.json")

    def gate(self, *args):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = gate.main(["--json", *map(str, args)])
        return code, json.loads(output.getvalue())

    def test_owner_and_cluster_overlap_fail_with_full_coverage(self):
        splits = gate.load(gate.PRACTICE / "splits.json")
        data = gate.keyed(self.ideas)
        dev, held = splits["dev"][0], splits["held_out"][0]
        gate.check_splits(self.ideas, splits)
        leak = copy.deepcopy(splits)
        leak["cluster"][dev] = leak["cluster"][held]
        with self.assertRaisesRegex(ValueError, "cluster leakage"):
            gate.check_splits(self.ideas, leak)
        owner = data[dev]["answers"][0]["repo"].split("/")[0].upper()
        data[held]["answers"][0]["repo"] = owner + "/other"
        with self.assertRaisesRegex(ValueError, "owner leakage"):
            gate.check_splits(self.ideas, splits)

    def test_runner_split_and_injected_queries(self):
        entry = self.ideas[0]
        path = self.folder / "suite.json"
        entry.pop("phrase", None)
        entry.pop("phrases", None)
        path.write_text(json.dumps({"ideas": [entry]}))
        self.assertEqual(runner.suite_ideas(path, "held_out"), [])
        self.assertEqual(len(runner.suite_ideas(path, "control")), 8)
        with patch("sys.argv", ["run", "--settings", "settings", "--suite", str(path),
                                "--split", "dev", "--inject-queries"]), patch.object(runner, "load_index"), \
                patch.object(runner, "one_idea", return_value=({"error": "fixture"}, 1)) as invoke, \
                patch.object(runner, "OUT", self.folder / "out.json"), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(runner.main(), 0)
        self.assertEqual(invoke.call_args.args[-1], list(dict.fromkeys(a["found_by"] for a in entry["answers"])))

    def test_schema_only_and_executed_canaries(self):
        self.assertEqual(self.gate()[0], 0)
        cases = self.canaries["sanity_canaries"]
        missing = self.folder / "sanity.py"
        self.assertEqual(gate.check_sanity(cases, missing), "schema_only")
        with self.assertRaises(ValueError):
            gate.check_sanity(cases[:-1], missing)
        bad = copy.deepcopy(cases)
        bad[0]["checks"][0]["expected"]["eligible_positive"] = 0
        with self.assertRaises(ValueError):
            gate.check_sanity(bad, missing)
        missing.write_text("def run_sanity_check(**kwargs): return {}")
        with self.assertRaisesRegex(ValueError, "exact failed"):
            gate.check_sanity(cases, missing)
        controls = self.canaries["control_ideas"]
        controls[0]["replay_candidates"] = []
        with self.assertRaisesRegex(ValueError, "missed"):
            gate.check_controls(controls)

    def test_comparison(self):
        rows = self.ideas[:4] + self.canaries["control_ideas"][:1]
        def run(name, ranks, seconds):
            path = self.folder / name
            results = [dict(id=row["id"], ranks={row["answers"][0]["repo"]: rank}, seconds=time)
                       for row, rank, time in zip(rows, ranks, seconds)]
            path.write_text(json.dumps({"ideas": results}))
            return path

        before = run("before", [21, 5, 20, 9, 1], [10]*5)
        after = run("after", [20, 2, 21, 12, 2], [61, 10, 10, 10, 10])
        code, result = self.gate("--baseline", before, "--candidate", after)
        self.assertEqual(code, 1)
        self.assertEqual(result["wins"], [r["id"] for r in rows[:2]])
        self.assertEqual(result["losses"], [r["id"] for r in rows[2:4]])
        self.assertEqual(result["control_regressions"], [rows[-1]["id"]])
        self.assertEqual(result["budget_breaches"], [rows[0]["id"]])
        self.assertAlmostEqual(result["mrr_at_20_delta"], (1/2 - 1/5 + 1/12 - 1/9)/4)
        self.assertEqual(self.gate("--baseline", before, "--candidate", before, "--min-net-wins", 1)[0], 1)
        self.assertEqual(self.gate("--baseline", before, "--candidate", before)[0], 0)
