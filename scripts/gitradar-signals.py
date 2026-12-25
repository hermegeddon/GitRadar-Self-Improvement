#!/usr/bin/env python3
"""Enrich a verified discovery cohort without republishing any discovery files."""

import argparse
import importlib.util
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import urllib.request
from contextlib import closing
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

if __name__ == "__main__":
    sys.dont_write_bytecode = True

import gitradar_signals_core as signals
from gitradar_signals_core import FetchError


MAX_RETRY_WAIT = 60


class SettingsError(Exception):
    """Configuration errors have the same exit status as discovery."""


def load_radar(settings, mode):
    script = Path(__file__).with_name("gitradar-discover.py")
    spec = importlib.util.spec_from_file_location("gitradar_discover_for_signals", script)
    radar = importlib.util.module_from_spec(spec)
    original = sys.argv
    try:
        sys.argv = [str(script), "--settings", settings, "--mode", mode]
        spec.loader.exec_module(radar)
    except SystemExit as exc:
        if exc.code != 2:
            raise
        raise SettingsError("invalid discovery settings") from exc
    except radar.SettingsError as exc:
        raise SettingsError(str(exc)) from exc
    finally:
        sys.argv = original
    return radar


def committed(radar, latest):
    pointer = Path(radar.COMMIT_FILE)
    manifest = Path(radar.MANIFEST_FILE)
    days = [pointer.parent]
    if latest:
        days = sorted((day for day in Path(radar.OUTPUT_DIR).glob("????-??-??")
                       if day.name <= radar.DATE_STR and re.fullmatch(r"\d{4}-\d\d-\d\d", day.name)),
                      reverse=True)
    try:
        for day in days:
            radar.COMMIT_FILE = str(day / pointer.name)
            radar.MANIFEST_FILE = str(day / manifest.name)
            result = radar.read_committed_discoveries(radar.DISCOVERIES_MODE_FILE)
            if not result:
                continue
            payload, commit = result
            if (commit["mode"] == radar.MODE and commit["date"] == day.name
                    and commit["manifest_file"] == manifest.name
                    and isinstance(payload, dict) and payload.get("mode", radar.MODE) == radar.MODE
                    and isinstance(payload.get("repos"), list)):
                return payload["repos"], commit["generation"]
    finally:
        radar.COMMIT_FILE, radar.MANIFEST_FILE = str(pointer), str(manifest)
    return None


def library_repo(path):
    try:
        with path.open(encoding="utf-8") as page:
            if page.readline().strip() != "---":
                return None
            fields = {}
            for line in page:
                if line.strip() == "---":
                    break
                key, _, value = line.partition(":")
                fields[key] = value.strip().strip("\"'")
            else:
                return None
    except (OSError, UnicodeError):
        return None
    return signals.resolve_library_repo(fields)


def library_priority(previous, name):
    row = previous.get(name, {})
    checked = row.get("vitality_checked_at")
    return bool(row.get("overview_error")), checked is not None, checked or "", name


def select_targets(radar, rows, previous, top):
    weekly = radar.MODE == "weekly"
    selected = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        if weekly:
            if row.get("new_activity") is not True:
                continue
        elif row.get("classification") == "NOISE" or len(selected) >= top:
            continue
        name = signals.repo_name(row.get("full_name"))
        if name:
            selected.setdefault(name, row)

    snapshot = set(selected) if weekly else set()
    folder = radar.SETTINGS["index.library_dir"]
    cap = radar.SETTINGS["signals.library_cap"]
    if folder and cap:
        candidates = set()
        for page in Path(folder).glob("*.md"):
            if page.name == "index.md" or page.is_symlink():
                continue
            name = library_repo(page)
            if not name or name in selected:
                continue
            if not previous.get(name, {}).get("vitality_stale", True):
                continue
            candidates.add(name)
        ordered = sorted(candidates, key=lambda name: library_priority(previous, name))
        for name in ordered[:cap]:
            selected[name] = {}
    return selected, snapshot


def github_token():
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if not token:
        try:
            token = subprocess.run(["gh", "auth", "token"], check=True, capture_output=True,
                                   text=True, timeout=10).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            pass
    if not token:
        raise ValueError("signals requires GITHUB_TOKEN or gh auth token")
    return token


class SafeRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urlsplit(newurl)
        if target.scheme != "https" or code not in (301, 307):
            return None
        same_host = target.netloc.lower() == "api.github.com"
        if req.data is not None and not same_host:
            return None
        # Copy only the request's redirectable fields. urllib regenerates Host for the target.
        outgoing = Request(newurl, data=req.data, method=req.get_method(), headers=dict(vars(req)["headers"]))
        if not same_host:
            outgoing.remove_header("Host")
            outgoing.remove_header("Authorization")
        return outgoing


REPLAY_FIELDS = ("Link", "Retry-After", "X-RateLimit-Remaining", "X-RateLimit-Reset",
                 "Content-Type", "Content-Encoding")


def replay_fields(response):
    """Project HTTP errors and normal answers onto the recorder's retained fields only."""
    fields = getattr(response, "headers", None)
    if not fields:
        return {}
    return {key: fields[key] for key in REPLAY_FIELDS if key in fields}


def retry_delay(headers):
    retry = headers.get("Retry-After")
    try:
        if retry is not None:
            if retry.isdigit():
                return int(retry)
            return max(0, parsedate_to_datetime(retry).timestamp() - time.time())
        if headers.get("X-RateLimit-Remaining") == "0":
            return max(0, int(headers["X-RateLimit-Reset"]) - time.time())
    except (KeyError, ValueError, TypeError, OverflowError):
        return 0
    return 0


class GitHub:
    def __init__(self, token, agent):
        self.request_fields = {"Authorization": "Bearer " + token, "User-Agent": agent}
        self.resume_at = 0
        self.rate_limited = None

    def fetch(self, path, *, query=None, raw=False):
        if self.rate_limited is not None:
            raise FetchError("rate limit wait exceeds cap", self.rate_limited)
        data = json.dumps({"query": query}).encode() if query else None
        headers = dict(self.request_fields)
        headers["Accept"] = "application/vnd.github.raw+json" if raw else "application/vnd.github+json"
        if query:
            headers["Content-Type"] = "application/json"
        req = Request("https://api.github.com/" + path, data=data, headers=headers)
        for attempt in range(2):
            wait = self.resume_at - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            try:
                with urllib.request.urlopen(req, timeout=30) as response:
                    fields = replay_fields(response)
                    delay = retry_delay(fields)
                    if delay > MAX_RETRY_WAIT:
                        # Keep the final good response but stop making calls for this run.
                        self.rate_limited = 429
                    else:
                        self.resume_at = time.monotonic() + delay
                    if response.status == 204:
                        return 204, fields, None
                    body = response.read()
                    value = raw_text(body, fields) if raw else json.loads(body)
                    return response.status, fields, value
            except HTTPError as exc:
                delay = retry_delay(replay_fields(exc))
                exc.close()
                if delay > MAX_RETRY_WAIT:
                    self.rate_limited = exc.code
                    raise FetchError("rate limit wait exceeds cap", exc.code) from None
                self.resume_at = time.monotonic() + delay
                if delay and not attempt and exc.code in (403, 429, 503):
                    continue
                raise FetchError(f"HTTP {exc.code}", exc.code) from None
            except (OSError, HTTPException, ValueError) as exc:
                cause = exc.reason if isinstance(exc, URLError) else exc
                if isinstance(cause, TimeoutError):
                    raise FetchError("request timed out", "timeout") from None
                raise FetchError("request failed") from None

    def graphql(self, query):
        return self.fetch("graphql", query=query)[2]

    def resource(self, name, endpoint, params="", *, raw=False):
        path = f"repos/{name}/{endpoint}"
        return self.fetch(path + ("?" + params if params else ""), raw=raw)

    def count(self, name, endpoint):
        suffix = "&anon=1" if endpoint == "contributors" else ""
        try:
            status, headers, body = self.resource(name, endpoint, "per_page=1" + suffix)
            return signals.link_count(endpoint, status, headers.get("Link"), body)
        except FetchError as exc:
            return signals.link_count(endpoint, exc.status, None, None)

    def tree(self, name, overview):
        sha = overview["head_sha"]
        if not sha:
            raise FetchError("no default branch")
        tree = self.resource(name, "git/trees/" + quote(sha, safe=""), "recursive=1")[2]
        paths, stats = signals.tree_stats(tree)
        stats.update(tree_pushed_at=overview["pushed_at"], tree_head_sha=sha,
                     commit_count=self.count(name, "commits"),
                     contributor_count=self.count(name, "contributors"))
        return paths, stats

    def owner(self, name):
        info = self.fetch("users/" + name.split("/")[0])[2]
        if not signals.utc_time(info["created_at"]) or type(info["followers"]) is not int:
            raise FetchError("invalid owner")
        return {"owner_created_at": info["created_at"], "owner_followers": info["followers"]}

    def readme(self, name, sha):
        ref = "ref=" + quote(sha, safe="") if sha else ""
        try:
            status, _, text = self.resource(name, "readme", ref, raw=True)
            if status != 200:
                raise FetchError("incomplete README")
            return text
        except FetchError as exc:
            if exc.status == 404:
                return ""
            raise


def raw_text(body, fields):
    """Accept only inspectable UTF-8 text, never a JSON file-content envelope."""
    media = fields.get("Content-Type", "").lower().partition(";")[0]
    if (fields.get("Content-Encoding", "identity").lower() != "identity"
            or ("json" in media and media != "application/vnd.github.raw+json")):
        raise FetchError("expected plain README text")
    text = body.decode("utf-8-sig")
    if any(ord(char) < 32 and char not in "\t\r\n" for char in text):
        raise FetchError("non-text README")
    if text.lstrip().startswith("{"):
        try:
            value = json.loads(text)
        except ValueError:
            return text
        if isinstance(value, dict) and ("content" in value or "encoding" in value):
            raise FetchError("unexpected README envelope")
    return text


def overview_fields(data):
    branch = data["defaultBranchRef"]
    spdx = (data["licenseInfo"] or {}).get("spdxId")
    if (not signals.utc_time(data["createdAt"]) or type(data["stargazerCount"]) is not int
            or type(data["isFork"]) is not bool or type(data["isArchived"]) is not bool
            or (data["pushedAt"] and not signals.utc_time(data["pushedAt"]))
            or (branch and not isinstance(branch["target"]["oid"], str))
            or (branch and not isinstance(branch["name"], str))
            or (spdx is not None and not isinstance(spdx, str))
            or (data.get("description") is not None and not isinstance(data["description"], str))):
        raise FetchError("invalid overview")
    return {
        "repo_created_at": data["createdAt"], "pushed_at": data["pushedAt"],
        "head_sha": branch["target"]["oid"] if branch else None,
        "default_branch": branch["name"] if branch else None,
        "stars": data["stargazerCount"], "is_fork": data["isFork"],
        "is_archived": data["isArchived"], "license_spdx": spdx,
        "has_license": bool(spdx and spdx not in ("NOASSERTION", "NONE")),
    }


def measure(family, now, fetch):
    """Retain the last successful measurement and timestamp on failed refresh."""
    try:
        values = fetch()
        values[family + "_checked_at"] = now
        values[family + "_error"] = None
        return values
    except FetchError as exc:
        return {family + "_error": str(exc)}
    except (TypeError, ValueError, KeyError, AttributeError):
        return {family + "_error": "invalid " + family + " data"}


def history_fields(history, row, since, today):
    if isinstance(history, FetchError):
        raise history
    nodes, more = history
    # A fully paged rolling window may still omit the first years of a repo.
    total = row.get("commit_count")
    older = total > len(nodes) if total is not None else signals.utc_time(row["repo_created_at"]) < since
    return signals.vitality(nodes, row["repo_created_at"], today, more or older)


def metadata_for_scores(data, source):
    topics = source.get("topics")
    if isinstance(data.get("repositoryTopics"), dict):
        nodes = data["repositoryTopics"].get("nodes")
        if isinstance(nodes, list):
            topics = [node["topic"].get("name") for node in nodes
                      if isinstance(node, dict) and isinstance(node.get("topic"), dict)]
    language = source.get("language")
    if isinstance(data.get("primaryLanguage"), dict):
        language = data["primaryLanguage"].get("name")
    description = data.get("description", source.get("description"))
    return {
        "language": language if isinstance(language, str) else None,
        "topics": [t for t in topics if isinstance(t, str)] if isinstance(topics, list) else [],
        "description": description if isinstance(description, str) else "",
    }


def refresh_pitch(api, name, old, overview, metadata, timestamp):
    pushed_at = overview["pushed_at"]
    try:
        pitch = signals.readme_pitch(api.readme(name, overview["head_sha"]))
    except FetchError as exc:
        fields = {"pitch_error": str(exc)}
        # Record a known push now because the overview advances even if the README fails.
        if old.get("baseline_set_at") and pushed_at and old.get("pushed_at") != pushed_at:
            fields["activity_kind"] = "minor_or_code_push"
        return fields, None

    fields = signals.compare_pitch(old, metadata["description"], pitch,
                                   pushed_at, timestamp, topics=metadata["topics"])
    return fields, pitch


def reuse_tree(old, overview, pitch_fields):
    if not signals.tree_cached(old, overview["pushed_at"]) or old.get("tree_head_sha") != overview["head_sha"]:
        return False
    if pitch_fields["pitch_error"]:
        return True
    if old.get("pitch_error") or old.get("rubric_version") != "1":
        return False
    if old.get("platform_fit") not in ("windows-ok", "linux-or-wsl", "macos-only", "unknown"):
        return False
    if old.get("buy_in") not in ("hardware", "paid-api", "external-service", "self-contained", "unknown"):
        return False
    keys = ("description_sha256", "readme_pitch_sha256", "normalization_version")
    return all(pitch_fields[key] == old.get(key) for key in keys)


def enrich_repo(api, name, source, old, data, overview, history, stack, since, now):
    changes = {"overview": overview}
    if overview["overview_error"]:
        return changes

    timestamp = now.isoformat()
    metadata = metadata_for_scores(data, source)
    metadata["description"] = signals.normalize_text(metadata["description"])
    changes["pitch"], pitch = refresh_pitch(api, name, old, overview, metadata, timestamp)
    scores = {"relevance_score": signals.relevance_score(metadata, stack)}

    def collect_tree():
        paths, stats = api.tree(name, overview)
        platform, cost = signals.practicality(paths, metadata["topics"], metadata["description"], pitch)
        scores.update(platform_fit=platform, buy_in=cost, rubric_version="1")
        return stats

    # Cached verdicts stay untouched. A changed input needs the real path evidence.
    if reuse_tree(old, overview, changes["pitch"]):
        counts = {}
        for column, endpoint in (("commit_count", "commits"), ("contributor_count", "contributors")):
            if old.get(column) is None:
                counts[column] = api.count(name, endpoint)
        if counts:
            changes["tree"] = counts
    else:
        changes["tree"] = measure("tree", timestamp, collect_tree)

    row = {**old, **overview, **changes["pitch"], **changes.get("tree", {})}
    changes["vitality"] = measure("vitality", timestamp,
                                  lambda: history_fields(history, row, since, now.date()))
    changes["owner"] = measure("owner", timestamp, lambda: api.owner(name))
    row.update(changes["vitality"])
    row.update(changes["owner"])
    flags, penalty = signals.credibility(row, now.date())
    row["star_farm_penalty"] = penalty
    scores.update(caution_flags_json=flags, star_farm_penalty=penalty,
                  readiness_score=signals.readiness_score(row))
    changes["scores"] = scores
    return changes


def enrich(db, api, targets, previous, settings, stack, now, generation, snapshot):
    graph = signals.GraphQL(api.graphql)
    since = now - timedelta(days=settings["signals.vitality_window_days"])
    names = list(targets)
    failed = 0
    for start in range(0, len(names), signals.BATCH_SIZE):
        batch = names[start:start + signals.BATCH_SIZE]
        data = graph.batch(dict.fromkeys(batch, signals.OVERVIEW))
        overviews = {}
        for name, result in data.items():
            if isinstance(result, FetchError):
                overviews[name] = {"overview_error": str(result)}
            else:
                overviews[name] = measure("overview", now.isoformat(), lambda: overview_fields(result))
        heads = {name: row["head_sha"] for name, row in overviews.items() if row.get("head_sha")}
        histories = graph.histories(heads, since.isoformat(), settings["signals.vitality_max_pages"])
        for name in batch:
            changes = enrich_repo(api, name, targets[name], previous.get(name, {}), data[name],
                                  overviews[name], histories.get(name, ([], False)), stack, since, now)
            failed += any(values.get(family + "_error") for family, values in changes.items())
            with db:
                db.execute("BEGIN IMMEDIATE")
                for family, values in changes.items():
                    signals.upsert_family(db, name, family, values)
                if name in snapshot:
                    signals.record_weekly(db, generation, [name], now.isoformat())
    return failed


def run(args):
    radar = load_radar(args.settings, args.mode)
    settings = radar.SETTINGS
    scorer = radar._load_score_module()
    if scorer is None:
        raise SettingsError("signals requires the stack scorer")
    path = settings["scoring.stack_path"]
    try:
        stack = scorer.load_stack(path, strict=bool(path))
    except (ValueError, OSError, radar.SettingsError) as exc:
        raise SettingsError(f"scoring.stack_path: {exc}") from exc

    verified = committed(radar, args.from_latest)
    if verified is None:
        print(f"No verified committed {args.mode} generation available, skipping signals.")
        return 0
    rows, generation = verified
    top = args.top if args.top is not None else settings["signals.daily_top"]
    now = datetime.now(timezone.utc)
    # Even opening a WAL database in read-only mode can create -shm files.
    if args.dry_run:
        targets, _ = select_targets(radar, rows, {}, top)
        print(f"Dry run for {generation}, up to {len(targets)} targets before freshness checks.")
        return 0

    with closing(signals.open_writer(radar.SIGNALS_DB_FILE)) as db:
        previous = signals.load_previous(db, stale_after_days=settings["signals.stale_after_days"], as_of=now)
        targets, snapshot = select_targets(radar, rows, previous, top)
        if not targets:
            print("No eligible repositories.")
            return 0
        api = GitHub(github_token(), radar.USER_AGENT)
        # Keep requests visible to the replay harness while scoping redirect policy to this run.
        previous_opener = urllib.request._opener
        try:
            urllib.request.install_opener(build_opener(SafeRedirect()))
            failed = enrich(db, api, targets, previous, settings, stack, now, generation, snapshot)
        finally:
            urllib.request.install_opener(previous_opener)
    print(f"Processed {len(targets)} repositories for {generation}, {failed} with errors.")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["enrich"])
    parser.add_argument("--settings", required=True)
    parser.add_argument("--mode", choices=["daily", "weekly"], default="daily")
    parser.add_argument("--top", type=int)
    parser.add_argument("--from-latest", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    if args.top is not None and not 0 <= args.top <= 500:
        parser.error("--top must be between 0 and 500")
    try:
        return run(args)
    except SettingsError as exc:
        print(f"signals: {exc}", file=sys.stderr)
        return 2
    except (ValueError, OSError, sqlite3.Error) as exc:
        print(f"signals: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
