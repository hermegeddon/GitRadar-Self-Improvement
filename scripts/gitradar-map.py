#!/usr/bin/env python3
"""Build and query the optional landscape sidecar."""
import argparse
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import gitradar_map as landscape
from gitradar_dreaming import generate_dream_proposals, write_dreams
from gitradar_display import cache_path
from gitradar_local_installs import read_installs_cache
from gitradar_signals_core import read_repo_signals_map


def _arguments(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("build", "embed", "neighbors", "shelves", "dream"):
        command = commands.add_parser(name)
        command.add_argument("--settings")
        command.add_argument("--json", action="store_true")
        if name in ("build", "embed"):
            command.add_argument("--vectors-db")
        if name in ("build", "shelves"):
            command.add_argument("--twin-threshold", type=float)
        if name == "build":
            command.add_argument("--map-dir")
            command.add_argument("--python")
            command.add_argument("--if-enabled", action="store_true")
            command.add_argument("--skip-unchanged", action="store_true")
        elif name == "embed":
            command.add_argument("--endpoint")
            command.add_argument("--model")
            command.add_argument("--revision")
            command.add_argument("--force", action="store_true")
        elif name == "neighbors":
            command.add_argument("repo")
            command.add_argument("-n", type=int, default=3)
        elif name == "dream":
            command.add_argument("--count", type=int, choices=range(1, 9))
            command.add_argument("--deterministic", action="store_true")
    return parser.parse_args(argv)


def _load(name):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(f"gitradar-{name}.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run(args, radar):
    settings = radar.SETTINGS
    index = settings["index.db_path"]
    folder = landscape.resolve_map_dir(settings, radar.DATA_DIR)
    threshold = getattr(args, "twin_threshold", None)
    if threshold is None:
        threshold = settings["map.twin_threshold"]
    if not radar._is_similarity_float(threshold):
        raise landscape.MapError("Twin threshold must be in 0.80–0.99")
    if args.command == "build" and args.if_enabled and not settings["map.enabled"]:
        return dict(skipped=True, reason="map disabled")
    if args.command == "embed":
        endpoint = args.endpoint or settings["map.embed_endpoint"]
        revision = args.revision
        if revision is None and landscape.is_socket_endpoint(endpoint):
            revision = settings.get("meaning.revision")
        return landscape.embed_offline_vectors(
            index, args.vectors_db or settings["map.vectors_db_path"],
            endpoint=endpoint, model=args.model or settings["map.embed_model"], revision=revision or "",
            api_key=os.environ.get(settings["map.embed_api_key_env"], ""), timeout=settings["map.embed_timeout"],
            allow_remote=settings["map.embed_allow_remote"], force=args.force)

    db = settings.get("signals.db_path") or os.path.join(radar.DATA_DIR, "repo-signals.sqlite")
    signals = read_repo_signals_map(db, stale_after_days=settings["signals.stale_after_days"])
    if args.command == "build":
        return landscape.build_landscape_map(
            index, args.map_dir or folder, vectors_db_path=args.vectors_db or landscape.resolve_vectors_db(settings),
            signals_map=signals, twin_threshold=threshold, skip_unchanged=args.skip_unchanged or args.if_enabled)

    files = landscape.read_map_artifacts(folder)
    points = files["data"]
    if not points:
        raise landscape.MapError("Build the map first")
    if args.command == "neighbors":
        return landscape.top_neighbors_for([args.repo], points, signals_map=signals, limit=args.n)

    marks = radar.resolve_all_marks(radar.load_outcomes_strict())
    state = landscape._read_json(settings.get("studio.state_path") or Path(radar.DATA_DIR) / "studio-state.json")
    if not isinstance(state, dict):
        state = {}
    for key in ("comparisons", "dismissed_dreams"):
        if not isinstance(state.get(key), list):
            state[key] = []
    library = {key for key, row in landscape._repos(index).items() if landscape._list(row.get("library_pages"))}
    if args.command == "shelves":
        return landscape.compute_shelves(files, marks=marks, signals_map=signals, library_repos=library,
                                         comparisons=state.get("comparisons"), twin_threshold=threshold)
    if not files["groups"]:
        raise landscape.MapError("Missing map groups")
    ideas = _load("studio").read_ideas(settings["studio.ideas_dir"]) if settings.get("studio.ideas_dir") else []
    installs = read_installs_cache(cache_path(settings, radar.DATA_DIR), ttl_seconds=settings["local_installs.ttl_seconds"])
    doc = generate_dream_proposals(points, files["groups"], marks=marks, signals_map=signals,
                                   installs=installs, library_pages=library, existing_ideas=ideas,
                                   dismissed_ids=state.get("dismissed_dreams", []), settings=settings,
                                   count=args.count, deterministic=args.deterministic)
    write_dreams(folder, doc)
    return doc


def main():
    if os.environ.get("DRY_RUN") == "1":
        print(json.dumps({"dry_run": True, "skipped": True}) if "--json" in sys.argv[1:]
              else "[DRY_RUN] map command skipped")
        return 0
    args = _arguments(sys.argv[1:])
    # Discovery reads a separate --settings token at import time, including for --settings=PATH.
    original = sys.argv
    try:
        sys.argv = [original[0], "--settings", args.settings] if args.settings else [original[0]]
        radar = _load("discover")
    finally:
        sys.argv = original
    try:
        try:
            result = _run(args, radar)
        except landscape.MissingPackages:
            python = args.python or radar.SETTINGS["map.python_path"]
            if (not python or not os.path.isfile(python) or not os.access(python, os.X_OK)
                    or os.environ.get("GITRADAR_MAP_REEXEC") == "1"):
                raise
            command = [python, os.path.abspath(__file__), *sys.argv[1:]]
            return subprocess.run(command, env=dict(os.environ, GITRADAR_MAP_REEXEC="1"), check=False).returncode
    except (landscape.MapError, radar.OutcomesUnreadable, sqlite3.Error, OSError, ValueError,
            RuntimeError, KeyError, TypeError, OverflowError) as error:
        print(f"Map command failed: {error}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=None if args.json else 2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
