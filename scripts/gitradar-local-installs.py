#!/usr/bin/env python3
"""Refresh the local install snapshot outside the Studio request path."""

import argparse
import builtins
import importlib.util
import io
import json
import os
import sys
from contextlib import redirect_stderr
from pathlib import Path


_RADAR_SCRIPT = Path(__file__).with_name("gitradar-discover.py")


class _ArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        # The standard error can echo a supplied settings path or unexpected argument.
        super().error("invalid arguments (see --help)")


def _settings_only_import(name, *args, **kwargs):
    # Discovery's file-lock calls are outside its import-time settings code.
    # Limit the Windows accommodation to this module's import namespace.
    if name == "fcntl":
        return None
    return builtins.__import__(name, *args, **kwargs)


def _load_radar(settings_path):
    spec = importlib.util.spec_from_file_location("gitradar_discover_for_local_installs", _RADAR_SCRIPT)
    radar = importlib.util.module_from_spec(spec)
    if sys.platform == "win32":
        radar.__dict__["__builtins__"] = dict(vars(builtins), __import__=_settings_only_import)
    real_argv = sys.argv
    original_dry_run = os.environ.pop("DRY_RUN", None)
    try:
        sys.argv = ["gitradar-local-installs.py"]
        if settings_path is not None:
            sys.argv.extend(["--settings", settings_path])
        # Discovery includes values and file paths in its diagnostics.
        with redirect_stderr(io.StringIO()):
            spec.loader.exec_module(radar)
    finally:
        sys.argv = real_argv
        if original_dry_run is not None:
            os.environ["DRY_RUN"] = original_dry_run
        else:
            os.environ.pop("DRY_RUN", None)
    return radar


def main(argv=None):
    parser = _ArgumentParser(description=__doc__)
    parser.add_argument("--settings", metavar="PATH", help="radar settings JSON")
    parser.add_argument("--dry-run", action="store_true", help="scan without writing the cache")
    parser.add_argument("--json", action="store_true", help="print the snapshot as JSON")
    args = parser.parse_args(argv)
    dry_run = args.dry_run or os.environ.get("DRY_RUN") == "1"

    # Importing adjacent scripts must not create bytecode files during a dry run.
    write_bytecode = sys.dont_write_bytecode
    try:
        sys.dont_write_bytecode = True
        from gitradar_local_installs import scan_local_installs, write_installs_cache

        radar = _load_radar(args.settings)
    except (SystemExit, OSError, ValueError, RecursionError):
        print("Could not load local installs settings.", file=sys.stderr)
        return 2
    finally:
        sys.dont_write_bytecode = write_bytecode

    payload = scan_local_installs(
        radar.SETTINGS["local_installs.roots"],
        max_depth=radar.SETTINGS["local_installs.max_depth"],
        external_manifest_path=radar.SETTINGS["local_installs.external_manifest_path"],
    )
    if not dry_run:
        try:
            write_installs_cache(radar.LOCAL_INSTALLS_CACHE_FILE, payload)
        except OSError as exc:
            print(exc, file=sys.stderr)
            return 1
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        stats = payload["stats"]
        action = "Scanned" if dry_run else "Cached"
        print(f"{action} {stats['installed']} installed, {stats['cloned']} cloned, {stats['overlaps']} overlaps.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
