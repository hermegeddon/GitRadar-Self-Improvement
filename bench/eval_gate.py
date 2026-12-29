#!/usr/bin/env python3
"""Check practice-set isolation, offline controls, sanity contracts, and paired runs."""

import argparse
from collections import Counter
from datetime import datetime
import json
import math
from pathlib import Path
import re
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
    for row in controls:
        pool = row["replay_candidates"]
        require(row["idea"] and isinstance(pool, list) and row["answers"], "invalid replay fixture")
        order = [repo.lower() for repo in pool[:20]]
        for answer in row["answers"]:
            require(answer["repo"].lower() in order, f"{row['id']} missed {answer['repo']} in replay")


def matches(actual, expected):
    if isinstance(expected, dict):
        return isinstance(actual, dict) and all(k in actual and matches(actual[k], v) for k, v in expected.items())
    if isinstance(expected, list):
        return isinstance(actual, list) and all(any(matches(row, item) for row in actual) for item in expected)
    return type(actual) is type(expected) and actual == expected


def check_sanity(cases, script):
    require(set(keyed(cases)) == SCENARIOS, "incomplete sanity scenarios")
    run = None
    if script.is_file():
        sys.path.insert(0, str(script.parent))
        try:
            run = runpy.run_path(str(script))["run_sanity_check"]
            require(callable(run), "missing sanity implementation")
        finally:
            sys.path.pop(0)
    subject = re.compile(r"[\w.-]+/[\w.-]+(?:::[\w/-]+)?")
    expected_checks = {"exact": 1, "parent_warning": 1, "sibling_isolation": 3, "staleness": 4}
    for case in cases:
        inputs = case["inputs"]
        require(isinstance(inputs["outcomes"]["events"], dict) and isinstance(inputs["signals"], dict)
                and isinstance(inputs["now"], str), "invalid sanity inputs")
        datetime.fromisoformat(inputs["now"].replace("Z", "+00:00"))
        for key, event in inputs["outcomes"]["events"].items():
            finding, verdict = event["finding"], event["state"]
            require(subject.fullmatch(finding) and verdict in ("useful", "irrelevant")
                    and key == f"{finding}|{verdict}", "invalid fixture verdict")
        for key, signal in inputs["signals"].items():
            require(subject.fullmatch(key) and isinstance(signal, dict), "invalid fixture signal")
        checks = case["checks"]
        require(isinstance(checks, list) and len(checks) == expected_checks.get(case["id"], 2)
                and len({c["target"] for c in checks}) == len(checks), "missing sanity expectations")
        for check in checks:
            target, expected = check["target"], check["expected"]
            require(subject.fullmatch(target) and isinstance(expected, dict) and expected
                    and expected.keys() <= {"eligible_positive", "repo_or_child_matches", "stale_recheck_suggested"},
                    "invalid sanity expectation")
            for key, value in expected.items():
                require(isinstance(value, list) if key == "repo_or_child_matches" else type(value) is bool,
                        f"invalid expectation for {key}")
            if run:
                require(matches(run(target=target, **inputs), expected), f"{case['id']} failed for {target}")
    return "executed" if run else "schema_only"


def result_rank(row, answers):
    require("error" not in row and isinstance(row["ranks"], dict), f"failed idea {row['id']}")
    ranks = {repo.lower(): rank for repo, rank in row["ranks"].items()}
    require(all(type(rank) is int and rank > 0 for rank in ranks.values()), "invalid rank")
    return min([21] + [ranks.get(repo, 21) for repo in answers])


def compare(baseline, candidate, fixtures, controls, max_seconds):
    before, after = keyed(baseline["ideas"]), keyed(candidate["ideas"])
    require(before.keys() == after.keys() and before.keys() <= fixtures.keys(), "unmatched result IDs")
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
                control_regressions=regressions, budget_breaches=breaches)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for option in ("ideas", "splits", "canaries"):
        parser.add_argument("--" + option, type=Path, default=PRACTICE / (option + ".json"))
    parser.add_argument("--baseline", type=Path)
    parser.add_argument("--candidate", type=Path)
    parser.add_argument("--min-net-wins", type=int, default=0)
    parser.add_argument("--max-seconds", type=float, default=60)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    result = {"passed": False}
    try:
        ideas, canaries = load(args.ideas)["ideas"], load(args.canaries)
        result["small_repo_ideas"] = check_splits(ideas, load(args.splits))
        controls = canaries["control_ideas"]
        check_controls(controls)
        result["controls_replayed"] = len(controls)
        result["sanity_mode"] = check_sanity(canaries["sanity_canaries"], SCRIPTS / "gitradar_sanity.py")
        require(bool(args.baseline) == bool(args.candidate), "supply baseline and candidate together")
        require(math.isfinite(args.max_seconds) and args.max_seconds >= 0, "invalid time budget")
        if args.baseline:
            result.update(compare(load(args.baseline), load(args.candidate), keyed(ideas + controls),
                                  keyed(controls), args.max_seconds))
            require(not result["control_regressions"] and not result["budget_breaches"]
                    and result["net_wins"] >= args.min_net_wins, "comparison failed")
        result["passed"] = True
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        result["error"] = str(error)
    print(json.dumps(result, indent=None if args.json else 2))
    return int(not result["passed"])


if __name__ == "__main__":
    sys.exit(main())
