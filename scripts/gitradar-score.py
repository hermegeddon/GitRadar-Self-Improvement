#!/usr/bin/env python3
"""
GitRadar Scoring and Classification Script
Reads discoveries.json from the discovery step, scores each repo,
classifies into labels (ADOPT, EXTRACT, FORK/PRODUCT, PLUGIN/SKILL, INSPIRATION, NOISE),
and outputs recommendations.json.

Usage:
    python3 scripts/gitradar-score.py [--stack PATH] [--input DISCOVERIES_JSON] [--output RECOMMENDATIONS_JSON]

Defaults:
    --input: data/discoveries.json
    --output: data/recommendations.json
"""

import json
import os
import sys
import argparse
from datetime import datetime, timezone
import math

# Paths
DATA_DIR = os.path.join(os.path.dirname(__file__), "..", "data")
STACK_FILE = os.path.join(os.path.dirname(__file__), "..", "config", "stack.json")

def _check_weight(key, value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{key} must be a finite number")


def _validate_stack(stack, defaults, *, strict):
    if not isinstance(stack, dict):
        raise ValueError("stack must be a JSON object")
    for key, value in stack.items():
        if strict and key not in defaults:
            raise ValueError(f"unknown stack key: {key}")
        default = defaults.get(key)
        if isinstance(default, dict):
            if not isinstance(value, dict):
                raise ValueError(f"{key} must be an object of weights")
            for name, weight in value.items():
                _check_weight(f"{key}.{name}", weight)
        elif isinstance(default, list):
            if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
                raise ValueError(f"{key} must be a list of strings")
        elif key == "topic_bonus":
            _check_weight(key, value)


def load_stack(path=None, *, strict=False):
    """Only the implicit bundled file may fall back to built-in preferences."""
    # Built-in defaults (same as in config/stack.json)
    defaults = {
        "name": "default",
        "description": "Default tech stack preferences for scoring",
        "languages": {
            "python": 30,
            "typescript": 30,
            "javascript": 20,
            "rust": 25,
            "go": 20,
            "kotlin": 15,
            "swift": 15,
            "c++": 10,
            "java": 10,
            "shell": 5,
            "lua": 10,
            "zig": 15
        },
        "frameworks": {
            "react": 30,
            "react-native": 35,
            "expo": 30,
            "flutter": 25,
            "nextjs": 20,
            "vue": 15,
            "django": 15,
            "fastapi": 20
        },
        "ecosystem_keywords": [
            "mcp",
            "agent-framework",
            "agent-sdk",
            "developer-tools",
            "ai-agents",
            "llm",
            "llmops",
            "prompt-engineering",
            "function-calling",
            "tool-use",
            "cli",
            "automation",
            "devops",
            "react-native",
            "expo",
            "convex",
            "supabase",
            "flutter",
            "typescript",
            "python",
            "rust"
        ],
        "topic_bonus": 10,
        "license_preferences": {
            "MIT": 10,
            "Apache-2.0": 9,
            "BSD-2-Clause": 8,
            "BSD-3-Clause": 8,
            "MIT-0": 10,
            "0BSD": 8,
            "Unlicense": 7,
            "CC0-1.0": 6,
            "GPL-2.0": 4,
            "GPL-3.0": 3,
            "AGPL-3.0": 2,
            "LGPL-2.1": 5,
            "LGPL-3.0": 5,
            "MPL-2.0": 6,
            "BSL-1.0": 5
        },
        "noise_description_keywords": [
            "mod menu", "hack", "cheat", "spoofer", "aimbot", "wallhack",
            "unlocker", "crack", "cracked", "free download", "spammer"
        ]
    }
    source = STACK_FILE if path is None else path
    strict = strict or path is not None
    try:
        with open(source, encoding="utf-8") as f:
            user_stack = json.load(f)
        _validate_stack(user_stack, defaults, strict=strict)
    except OSError:
        if strict:
            raise
        return defaults
    except (ValueError, OverflowError, RecursionError) as exc:
        if strict:
            raise ValueError(f"invalid stack in {source}: {exc}") from exc
        return defaults

    # Weight maps have one numeric leaf per preference. Lists replace the entire selection.
    for key, value in user_stack.items():
        if isinstance(defaults.get(key), dict):
            defaults[key].update(value)
        else:
            defaults[key] = value
    return defaults

def load_json_file(filepath):
    """Load a JSON file, return empty dict if not found or invalid."""
    if not os.path.exists(filepath):
        return {}
    try:
        with open(filepath) as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return {}

def parse_date(date_str):
    """Parse ISO date string to datetime object."""
    if not date_str:
        return None
    try:
        # Handle Z suffix and timezone
        if date_str.endswith('Z'):
            date_str = date_str[:-1] + '+00:00'
        return datetime.fromisoformat(date_str)
    except Exception:
        return None

def stars_score(stars):
    """Score based on stars using log scale.

    ``stars`` may be None when metadata could not be fetched. That is an
    unknown measurement, not a measured zero: it contributes no star score
    and must not raise, so the row can still be scored, classified and
    rendered as unknown rather than crashing the run.
    """
    if stars is None:
        return 0.0
    if stars <= 0:
        return 0.0
    # log10(stars+1) * 5, capped at 20
    return min(20.0, math.log10(stars + 1) * 5)

def recency_score(created_at_str, *, as_of=None):
    """Score based on how recent the repo is."""
    created_at = parse_date(created_at_str)
    if not created_at:
        return 0.0
    now = as_of or datetime.now(timezone.utc)
    days_old = (now - created_at).days
    if days_old < 7:
        return 15.0
    elif days_old < 30:
        return 10.0
    elif days_old < 90:
        return 5.0
    else:
        return 0.0

def language_score(language, stack):
    """Score based on language match."""
    if not language:
        return 0.0
    language_key = str(language).lower()
    return float(stack["languages"].get(language_key, 0))

def framework_score(topics, stack):
    """Score based on framework match in topics."""
    if not topics:
        return 0.0
    frameworks = stack["frameworks"]
    scores = (frameworks.get(str(topic).lower(), 0) for topic in topics)
    return float(max(scores, default=0))

def description_score(description, stack):
    """Score based on description quality and noise keywords."""
    if not description:
        return 0.0
    desc_lower = description.lower()
    for keyword in stack["noise_description_keywords"]:
        if keyword in desc_lower:
            return 0.0  # Noise keyword found -> zero for description
    # If we get here, description is non-empty and no noise keywords
    return 10.0

def license_score(license_str, stack):
    """Score based on license."""
    if not license_str:
        return 0.0
    return float(stack["license_preferences"].get(license_str, 0))

def topic_bonus_score(topics, stack):
    """Bonus for ecosystem keywords in topics."""
    if not topics:
        return 0.0
    for topic in topics:
        if topic in stack["ecosystem_keywords"]:
            return float(stack["topic_bonus"])
    return 0.0

def raw_score(repo, stack, *, as_of=None):
    """Compute the total score for a repo."""
    # Stars — None means unknown, and contributes no star score.
    s_score = stars_score(repo.get("stars"))
    # Recency
    r_score = recency_score(repo.get("created_at", ""), as_of=as_of)
    # Language
    l_score = language_score(repo.get("language"), stack)
    # Framework
    f_score = framework_score(repo.get("topics", []), stack)
    # Description
    d_score = description_score(repo.get("description", ""), stack)
    # License
    lic_score = license_score(repo.get("license"), stack)
    # Topic bonus
    t_score = topic_bonus_score(repo.get("topics", []), stack)
    
    return s_score + r_score + l_score + f_score + d_score + lic_score + t_score


def stack_ceiling(stack):
    """Maximum of the seven components, independent of today's result set."""
    def peak(key):
        return max((float(v) for v in stack[key].values() if isinstance(v, (int, float))
                    and math.isfinite(v) and v > 0), default=0.0)
    topic = max(0.0, float(stack["topic_bonus"])) if stack["ecosystem_keywords"] else 0.0
    # Same addition order as raw_score, including fractional preferences.
    return 20.0 + 15.0 + peak("languages") + peak("frameworks") + 10.0 + peak("license_preferences") + topic


def scale_score(total, ceiling):
    """Keep the existing bands. Compress only the part above ADOPT's floor."""
    if total <= 80 or ceiling < 100:
        return max(0.0, min(100.0, total))
    if total >= ceiling:
        return 100.0
    if ceiling == 100:
        return min(99.99, total)
    # The list and JSON use hundredths. Never round a near miss to perfect.
    return min(99.99, 80.0 + 20.0 * (total - 80.0) / (ceiling - 80.0))


def compute_score(repo, stack, *, as_of=None):
    return scale_score(raw_score(repo, stack, as_of=as_of), stack_ceiling(stack))

def classify_repo(score):
    """Classify repo based on score."""
    if score >= 80:
        return "ADOPT"
    elif score >= 60:
        return "EXTRACT"
    elif score >= 50:
        return "FORK/PRODUCT"
    elif score >= 40:
        return "PLUGIN/SKILL"
    elif score >= 20:
        return "INSPIRATION"
    else:
        return "NOISE"

def main():
    parser = argparse.ArgumentParser(description="Score and classify GitRadar discoveries.")
    parser.add_argument("--stack", help="Stack preferences JSON file (default: config/stack.json)")
    parser.add_argument("--input", default=os.path.join(DATA_DIR, "discoveries.json"),
                        help="Input discoveries JSON file (default: data/discoveries.json)")
    parser.add_argument("--output", default=os.path.join(DATA_DIR, "recommendations.json"),
                        help="Output recommendations JSON file (default: data/recommendations.json)")
    args = parser.parse_args()

    try:
        stack = load_stack(args.stack) if args.stack is not None else load_stack()
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    # Load discoveries
    discoveries = load_json_file(args.input)
    if not discoveries or "repos" not in discoveries:
        print(f"ERROR: Could not load discoveries from {args.input}", file=sys.stderr)
        sys.exit(1)

    repos = discoveries.get("repos", [])
    scored_repos = []

    for repo in repos:
        score = compute_score(repo, stack)
        label = classify_repo(score)
        # Add score and label to the repo object
        repo_with_score = dict(repo)  # Shallow copy
        repo_with_score["score"] = round(score, 2)
        repo_with_score["label"] = label
        scored_repos.append(repo_with_score)

    # Build output
    output = {
        "collected_at": discoveries.get("collected_at"),
        "total_repos": len(scored_repos),
        "repos": scored_repos
    }

    # Write output
    os.makedirs(os.path.dirname(args.output), exist_ok=True)
    with open(args.output, "w") as f:
        json.dump(output, f, indent=2)

    # Print summary to stderr
    label_counts = {}
    for repo in scored_repos:
        label = repo["label"]
        label_counts[label] = label_counts.get(label, 0) + 1

    print(f"SCORED: {len(scored_repos)} repos", file=sys.stderr)
    for label, count in sorted(label_counts.items()):
        print(f"  {label}: {count}", file=sys.stderr)

if __name__ == "__main__":
    main()
