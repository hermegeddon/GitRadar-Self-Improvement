#!/usr/bin/env python3
"""Check practice-set isolation, offline controls, sanity contracts, and paired runs."""

import argparse
from collections import Counter
from datetime import datetime
import json
import math
from pathlib import Path
import os
from types import ModuleType
from unittest.mock import patch
import runpy
import sys

HERE = Path(__file__).resolve().parent
PRACTICE = HERE / "practice"
SCRIPTS = HERE.parent / "scripts"
SCENARIOS = {"exact", "renamed_or_transferred", "trivial_fork", "shadow_clone",
             "suspected_impersonator", "parent_warning", "sibling_isolation", "staleness"}


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def require(condition, message):
    if not condition:
        raise ValueError(message)


def keyed(rows):
    indexed = {row["id"]: row for row in rows}
    require(indexed and len(indexed) == len(rows), "missing or duplicate idea IDs")
    return indexed


def check_splits(ideas, splits):
    indexed = keyed(ideas)
    ids = splits["dev"] + splits["held_out"]
    require(Counter(ids) == Counter(indexed.keys()), "split coverage mismatch")
    require(set(splits["cluster"]) == set(ids), "missing or extra cluster assignments")
    partitions = []
    counts = {}
    for name in ("dev", "held_out"):
        partition = splits[name]
        require(len(partition) == 10, f"{name} must contain ten ideas")
        clusters = {splits["cluster"][i].strip().lower() for i in partition}
        require("" not in clusters, "empty cluster")
        repos = {answer["repo"].lower() for i in partition for answer in indexed[i]["answers"]}
        owners = {repo.split("/")[0] for repo in repos}
        partitions.append((owners, repos, clusters))
        counts[name] = sum(any(0 <= a["stars"] < 200 for a in indexed[i]["answers"]) for i in partition)
        require(counts[name] >= 5, f"too few small-repository ideas in {name}")
    for label, left, right in zip(("owner", "repository", "cluster"), *partitions):
        require(not left & right, f"cross-split {label} leakage: {sorted(left & right)}")
    return counts


def check_controls(controls):
    require(len(keyed(controls)) == 8, "expected eight distinct controls")
    # Native Windows lacks flock. A module without lock operations lets the
    # pure ranker import, and still fails if replay ever tries to acquire a lock.
    imports = {"fcntl": ModuleType("fcntl")} if os.name == "nt" else {}
    with patch.dict(sys.modules, imports), patch.object(sys, "path", sys.path.copy()):
        vote_order = runpy.run_path(str(SCRIPTS / "gitradar-index.py"))["vote_order"]
    for row in controls:
        lists = row["replay_lists"]
        require(row["idea"] and row["answers"] and isinstance(lists, list) and len(lists) >= 2,
                "invalid replay fixture")
        require(all(isinstance(pool, list) and pool for pool in lists), "empty replay search")
        ranks = [[repo.lower() for repo in pool] for pool in lists]
        require(len(set().union(*ranks)) > 20, "control pool must exercise the cutoff")
        order = vote_order(ranks, 20)
        for answer in row["answers"]:
            require(answer["repo"].lower() in order, f"{row['id']} missed {answer['repo']} in replay")
            require(order.index(answer["repo"].lower()) + 1 == row["expected_rank"],
                    f"{row['id']} changed rank in replay")


def matches(actual, expected):
    if isinstance(expected, dict):
        return isinstance(actual, dict) and all(k in actual and matches(actual[k], v) for k, v in expected.items())
    if isinstance(expected, list):
        if not expected:
            return isinstance(actual, list) and not actual
        return isinstance(actual, list) and all(any(matches(row, item) for row in actual) for item in expected)
    return type(actual) is type(expected) and actual == expected


def check_sanity(cases, script):
    require(set(keyed(cases)) == SCENARIOS, "incomplete sanity scenarios")
    with patch.object(sys, "path", [str(script.parent), str(SCRIPTS), *sys.path]):
        from gitradar_signals_core import canonical_subject_key
        run = runpy.run_path(str(script))["run_sanity_check"] if script.is_file() else None
        require(not script.is_file() or callable(run), "missing sanity implementation")
        for case in cases:
            check_scenario(case, canonical_subject_key, run)
    return "executed" if run else "schema_only"


def check_scenario(case, canonical_subject_key, run):
    expected_checks = {"exact": 1, "parent_warning": 1, "sibling_isolation": 3, "staleness": 8}
    inputs = case["inputs"]
    require(isinstance(inputs["outcomes"]["events"], dict) and isinstance(inputs["signals"], dict)
            and isinstance(inputs["now"], str) and inputs["now"].endswith("Z"), "invalid sanity inputs")
    datetime.fromisoformat(inputs["now"].replace("Z", "+00:00"))
    for key, event in inputs["outcomes"]["events"].items():
        finding, verdict = event["finding"], event["state"]
        require(canonical_subject_key(finding) == finding and isinstance(finding, str) and verdict in ("useful", "irrelevant")
                and key == f"{finding}|{verdict}", "invalid fixture verdict")
    for key, signal in inputs["signals"].items():
        require(canonical_subject_key(key) == key and isinstance(signal, dict), "invalid fixture signal")
    checks = case["checks"]
    require(isinstance(checks, list) and len(checks) == expected_checks.get(case["id"], 2)
            and len({c["target"] for c in checks}) == len(checks), "missing sanity expectations")
    for check in checks:
        target, expected = check["target"], check["expected"]
        require(isinstance(target, str) and canonical_subject_key(target) == target and isinstance(expected, dict) and expected
                and expected.keys() <= {"eligible_positive", "repo_or_child_matches", "stale_recheck_suggested"},
                "invalid sanity expectation")
        for key, value in expected.items():
            require(isinstance(value, list) if key == "repo_or_child_matches" else type(value) is bool,
                    f"invalid expectation for {key}")
        if run:
            require(matches(run(target=target, **inputs), expected), f"{case['id']} failed for {target}")


def result_rank(row, answers):
    require("error" not in row and isinstance(row["ranks"], dict), f"failed idea {row['id']}")
    ranks = {repo.lower(): rank for repo, rank in row["ranks"].items()}
    require(all(type(rank) is int and rank > 0 for rank in ranks.values()), "invalid rank")
    return min([21] + [ranks.get(repo, 21) for repo in answers])


def compare(baseline, candidate, fixtures, controls, splits, max_seconds):
    before, after = keyed(baseline["ideas"]), keyed(candidate["ideas"])
    require(before.keys() == after.keys() and before.keys() <= fixtures.keys(), "unmatched result IDs")
    require(controls.keys() <= before.keys(), "both runs must include every control")
    practice_ids = before.keys() - controls.keys()
    dev, held = set(splits["dev"]), set(splits["held_out"])
    require(practice_ids in (dev, held, dev | held), "expected a complete practice split")
    wins, losses, regressions, breaches = [], [], [], []
    rr_changes = []
    for ident, row in after.items():
        answers = [a["repo"].lower() for a in fixtures[ident]["answers"]]
        old, new = result_rank(before[ident], answers), result_rank(row, answers)
        seconds = row["seconds"]
        require(type(seconds) in (int, float) and math.isfinite(seconds) and seconds >= 0, "invalid duration")
        if seconds > max_seconds:
            breaches.append(ident)
        if ident in controls:
            if new > old:
                regressions.append(ident)
            continue

        if new < old and (old == 21 or old - new >= 3):
            wins.append(ident)
        if old < new and (new == 21 or new - old >= 3):
            losses.append(ident)
        rr_changes.append((1/new if new <= 20 else 0) - (1/old if old <= 20 else 0))
    return dict(wins=wins, losses=losses, net_wins=len(wins)-len(losses),
                mrr_at_20_delta=sum(rr_changes)/len(rr_changes) if rr_changes else 0,
                controls_compared=len(controls), control_regressions=regressions, budget_breaches=breaches)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for option in ("ideas", "splits", "canaries"):
        parser.add_argument("--" + option, type=Path, default=PRACTICE / (option + ".json"))
    parser.add_argument("--baseline", type=Path)
    parser.add_argument("--candidate", type=Path)
    parser.add_argument("--min-net-wins", type=int, default=0)
    parser.add_argument("--require-executed", action="store_true")
    parser.add_argument("--min-mrr-delta", type=float)
    parser.add_argument("--max-seconds", type=float, default=60)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    result = {"passed": False}
    try:
        ideas, canaries = load(args.ideas)["ideas"], load(args.canaries)
        splits = load(args.splits)
        result["small_repo_ideas"] = check_splits(ideas, splits)
        controls = canaries["control_ideas"]
        check_controls(controls)
        result["controls_replayed"] = len(controls)
        result["sanity_mode"] = check_sanity(canaries["sanity_canaries"], SCRIPTS / "gitradar_sanity.py")
        require(not args.require_executed or result["sanity_mode"] == "executed", "sanity execution required")
        require(args.min_mrr_delta is None or (args.baseline and math.isfinite(args.min_mrr_delta)),
                "MRR threshold requires paired results and a finite value")
        require(bool(args.baseline) == bool(args.candidate), "supply baseline and candidate together")
        require(math.isfinite(args.max_seconds) and args.max_seconds >= 0, "invalid time budget")
        if args.baseline:
            result.update(compare(load(args.baseline), load(args.candidate), keyed(ideas + controls),
                                  keyed(controls), splits, args.max_seconds))
            require(args.min_mrr_delta is None or result["mrr_at_20_delta"] >= args.min_mrr_delta,
                    "MRR delta below threshold")
            require(not result["control_regressions"] and not result["budget_breaches"]
                    and result["net_wins"] >= args.min_net_wins, "comparison failed")
        result["passed"] = True
    except (Exception, SystemExit) as error:
        result["error"] = str(error)
    print(json.dumps(result, indent=None if args.json else 2))
    return int(not result["passed"])


if __name__ == "__main__":
    sys.exit(main())
