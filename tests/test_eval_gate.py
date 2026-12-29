"""Deterministic coverage for the practice runner and comparison gate."""

import contextlib
import copy
from datetime import datetime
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

    def test_reversed_order_and_script_exits_fail_with_json(self):
        load_script = gate.runpy.run_path

        def reversed_ranker(path):
            vote_order = load_script(path)["vote_order"]
            return {"vote_order": lambda *args: vote_order(*args)[::-1]}

        with patch.object(gate.runpy, "run_path", side_effect=reversed_ranker):
            code, result = self.gate()
            self.assertEqual(code, 1)
            self.assertIn("changed rank", result["error"])
        with patch.object(gate.runpy, "run_path", side_effect=SystemExit("script stopped")):
            code, result = self.gate()
            self.assertEqual((code, result["passed"], result["error"]), (1, False, "script stopped"))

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
        self.assertEqual(len(runner.suite_ideas(runner.IDEAS, "control")), 8)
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
        target = controls[0]["answers"][0]["repo"]
        alternatives = list(dict.fromkeys(repo for ranks in controls[0]["replay_lists"] for repo in ranks
                                          if repo != target))
        controls[0]["replay_lists"] = [alternatives + [target]] * 2
        with self.assertRaisesRegex(ValueError, "missed"):
            gate.check_controls(controls)

    def test_runner_appends_controls_and_rejects_empty_selection(self):
        path = self.folder / "suite.json"
        path.write_text(json.dumps({"ideas": self.ideas[:1]}))
        output = self.folder / "custom-results.json"
        argv = ["run", "--settings", "settings", "--suite", str(path), "--out", str(output)]
        with patch("sys.argv", argv + ["--include-controls"]), patch.object(runner, "load_index"), \
                patch.object(runner, "one_idea", return_value=({"error": "fixture"}, 1)), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(runner.main(), 0)
        self.assertEqual(len(json.loads(output.read_text())["ideas"]), 9)
        for args in (["--split", "control"], ["--split", "held_out"], ["--only", "unknown"]):
            with patch("sys.argv", argv + args), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as e:
                runner.main()
            self.assertNotEqual(e.exception.code, 0)

    def test_require_execution_empty_buckets_and_lazy_imports(self):
        self.assertFalse(gate.matches([{"finding": "a/b"}], []))
        self.assertTrue(gate.matches([], []))
        with patch.object(gate, "SCRIPTS", self.folder):
            code, result = self.gate()
            self.assertEqual(code, 1)
            self.assertIn("gitradar-index.py", result["error"])
        script = self.folder / "gitradar_sanity.py"
        (self.folder / "canary_helper.py").write_text("message = 'lazy import worked'")
        core = "gitradar_signals_core.py"
        (self.folder / core).write_bytes((BENCH.parent / "scripts" / core).read_bytes())
        with patch.object(gate, "check_controls"), patch.object(gate, "SCRIPTS", self.folder):
            code, result = self.gate("--require-executed")
            self.assertEqual((code, result["sanity_mode"]), (1, "schema_only"))
            script.write_text("def run_sanity_check(**kw):\n    import canary_helper\n    raise RuntimeError(canary_helper.message)")
            code, result = self.gate()
        self.assertEqual(code, 1)
        self.assertEqual(result["error"], "lazy import worked")

    def test_staleness_fixtures_isolate_age_push_and_activity(self):
        case = gate.keyed(self.canaries["sanity_canaries"])["staleness"]
        inputs = case["inputs"]
        now = datetime.fromisoformat(inputs["now"].replace("Z", "+00:00"))
        evidence = set()
        for check in case["checks"]:
            key = check["target"]
            meta, signal = inputs["outcomes"]["verdict_meta"][key], inputs["signals"][key]
            permanent = meta["reason_code"] != "maturity" or signal.get("lineage_kind") == "suspected_impersonator"
            age = (now - datetime.fromisoformat(meta["recorded_at"].replace("Z", "+00:00"))).days
            pushed = signal["pushed_at"] > meta["pushed_at"]
            substantive = signal["activity_kind"] == "substantive_update"
            self.assertEqual(check["expected"]["stale_recheck_suggested"],
                             age >= 90 and (pushed or substantive) and not permanent)
            if not permanent:
                evidence.add((age, pushed, substantive))
        self.assertEqual(evidence, {(89, True, True), (90, True, True), (120, False, False),
                                    (90, True, False), (90, False, True)})

    def test_missing_controls_or_partial_split_fail(self):
        controls = self.canaries["control_ideas"]
        for selection in (self.ideas, self.ideas[:1], self.ideas[:1] + controls, self.ideas + controls[:-1]):
            path = self.folder / "partial.json"
            path.write_text(json.dumps({"ideas": [dict(id=r["id"], ranks={}, seconds=1) for r in selection]}))
            self.assertEqual(self.gate("--baseline", path, "--candidate", path)[0], 1)

    def test_comparison(self):
        controls = self.canaries["control_ideas"]
        dev = runner.suite_ideas(runner.IDEAS, "dev")
        rows = dev[:4] + controls[:1] + dev[4:] + controls[1:]
        def run(name, ranks, seconds):
            path = self.folder / name
            ranks += [1] * (len(rows) - len(ranks))
            seconds += [1] * (len(rows) - len(seconds))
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
        self.assertEqual(result["control_regressions"], [rows[4]["id"]])
        self.assertEqual(result["budget_breaches"], [rows[0]["id"]])
        self.assertAlmostEqual(result["mrr_at_20_delta"], (1/2 - 1/5 + 1/12 - 1/9)/10)
        self.assertEqual(result["controls_compared"], 8)
        self.assertEqual(self.gate("--baseline", before, "--candidate", before, "--min-mrr-delta", 0.01)[0], 1)
        self.assertEqual(self.gate("--baseline", before, "--candidate", before, "--min-net-wins", 1)[0], 1)
        self.assertEqual(self.gate("--baseline", before, "--candidate", before)[0], 0)
