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
from collections import defaultdict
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

import gitradar_rubric as rubric
import gitradar_sanity as sanity
import gitradar_subjects as subjects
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


def queue_targets(radar, previous, outcomes_marks, limit, library_repos=(), *, exclude=()):
    if not limit:
        return {}
    rows = {}
    seen_by_base = defaultdict(set)
    retries = set()
    filename = radar.SETTINGS["output.file_prefix"] + "-repos-daily.txt"
    for day in sorted(Path(radar.OUTPUT_DIR).glob("????-??-??"), reverse=True):
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day.name):
            continue
        try:
            lines = (day / filename).read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeError):
            continue
        current = None
        for line in lines:
            if line.startswith("[REPO]"):
                current = None
                match = re.match(r"^\[REPO\] (\S+) \|", line)
                name = signals.repo_name(match[1]) if match else None
                marks = outcomes_marks.get(name, {})
                if not name or marks.get("verdict") is not None or marks.get("known") is True:
                    continue
                seen_by_base[name.split("/")[1]].add(name)
                old = previous.get(name, {})
                if (old.get("lineage_kind") is not None and not old.get("vitality_stale")
                        and old.get("overview_error") is None):
                    if old.get("lineage_error") is None:
                        continue
                    retries.add(name)
                if name not in exclude and name not in rows:
                    current = rows[name] = {"full_name": match[1], "description": ""}
            elif current is not None and line.lstrip().startswith("Description:"):
                current["description"] = line.partition(":")[2].strip()
                current = None

    known_by_base = defaultdict(set)
    for value in set(library_repos) | previous.keys() | outcomes_marks.keys():
        name = signals.repo_name(value)
        if name:
            known_by_base[name.split("/")[1]].add(name)

    def priority(name):
        if name in retries:
            return 3
        basename = name.split("/")[1]
        if (len(basename) >= 4 and basename not in signals.GENERIC_REPO_NAMES
                and (len(seen_by_base[basename]) >= 2 or known_by_base[basename] - {name})):
            return 0
        if re.search(r"\b(fork|mirror|clone|adapted from)\b", rows[name]["description"], re.I):
            return 1
        return 2

    return {name: rows[name] for name in sorted(rows, key=priority)[:limit]}


def unresolved_deferrals(marks, signal_map):
    return signals.open_watches(marks, signals.alias_map(signal_map)).items()


def report_due(radar):
    marks = radar.resolve_all_marks(radar.load_outcomes())
    if not any(row.get("deferral") for row in marks.values()):
        return
    current = signals.read_repo_signals_map(radar.SIGNALS_DB_FILE)
    watches = unresolved_deferrals(marks, current)
    if not watches:
        return
    weekly = signals.read_latest_weekly_activity(radar.SIGNALS_DB_FILE)
    due = []
    for name, watch in watches:
        parent = name.partition("::")[0]
        if radar.deferral_status(watch, current.get(parent, {}), weekly.get(parent))["state"] == "due":
            due.append(name)
    if due:
        print(f"Due deferrals: {len(due)} ({', '.join(sorted(due)[:10])})")


def select_targets(radar, rows, previous, top, *, queue_limit=None):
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
    library_repos = set()
    if folder:
        candidates = set()
        for page in Path(folder).glob("*.md"):
            if page.name == "index.md" or page.is_symlink():
                continue
            name = library_repo(page)
            if not name:
                continue
            library_repos.add(name)
            if name in selected or queue_limit is not None:
                continue
            if not previous.get(name, {}).get("vitality_stale", True):
                continue
            candidates.add(name)
        ordered = sorted(candidates, key=lambda name: library_priority(previous, name))
        for name in ordered[:cap]:
            selected[name] = {}
    marks = radar.resolve_all_marks(radar.load_outcomes())
    if queue_limit is None and any(row.get("deferral") for row in marks.values()):
        # Resolve ID collisions on a copy: enrichment still needs the original writer baselines.
        resolved = signals._resolve_lineage_map({key: dict(row) for key, row in previous.items()})
        parents = {name.partition("::")[0] for name, _ in unresolved_deferrals(marks, resolved)}
        deferred = [name for name in parents
                    if name not in selected and (weekly or previous.get(name, {}).get("vitality_stale", True))]
        limit = max(20, cap) if weekly else cap
        for name in sorted(deferred, key=lambda name: library_priority(previous, name))[:limit]:
            selected[name] = {}
    if not weekly or queue_limit is not None:
        limit = queue_limit if queue_limit is not None else radar.SETTINGS["signals.queue_cap"]
        if limit:
            selected.update(queue_targets(radar, previous, marks, limit, library_repos, exclude=selected))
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
                    if raw == "manifest":
                        return response.status, fields, response.read(subjects.MAX_MANIFEST_BYTES + 1)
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
        _, stats = signals.tree_stats(tree)
        # GitHub contents paths are case sensitive.
        paths = [item["path"] for item in tree["tree"] if item["type"] == "blob"]
        stats.update(tree_pushed_at=overview["pushed_at"], tree_head_sha=sha,
                     commit_count=self.count(name, "commits"),
                     contributor_count=self.count(name, "contributors"))
        return paths, stats

    def manifest(self, name, sha, path):
        status, _, body = self.resource(name, "contents/" + quote(path), "ref=" + quote(sha, safe=""),
                                        raw="manifest")
        if status != 200 or not isinstance(body, bytes):
            raise FetchError("incomplete manifest")
        return body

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
    reference = data
    for _ in range(3):
        if not isinstance(reference, dict):
            raise FetchError("invalid parent")
        if (("databaseId" in reference and type(reference["databaseId"]) is not int)
                or ("nameWithOwner" in reference and not signals.repo_name(reference["nameWithOwner"]))
                or ("forkCount" in reference and type(reference["forkCount"]) is not int)
                or ("isArchived" in reference and type(reference["isArchived"]) is not bool)
                or ("stargazerCount" in reference and type(reference["stargazerCount"]) is not int)):
            raise FetchError("invalid repository reference")
        reference = reference.get("parent")
        if reference is None:
            break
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
    metadata = metadata_for_scores(data, {})
    return {
        "github_repo_id": data.get("databaseId"), "display_name": data.get("nameWithOwner"),
        "fork_count": data.get("forkCount"), "description_text": metadata["description"],
        "language": metadata["language"], "topics_json": json.dumps(metadata["topics"]),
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


def enrich_repo(api, name, source, old, data, overview, history, stack, since, now, trees):
    changes = {"overview": overview}
    if overview["overview_error"]:
        return changes, None

    timestamp = now.isoformat()
    metadata = metadata_for_scores(data, source)
    metadata["description"] = signals.normalize_text(metadata["description"])
    changes["pitch"], pitch = refresh_pitch(api, name, old, overview, metadata, timestamp)
    scores = {"relevance_score": signals.relevance_score(metadata, stack)}

    def collect_tree():
        paths, stats = api.tree(name, overview)
        trees[name] = paths
        platform, cost = signals.practicality([p.lower() for p in paths], metadata["topics"],
                                             metadata["description"], pitch)
        scores.update(platform_fit=platform, buy_in=cost, rubric_version="1")
        return stats

    # Cached verdicts stay untouched. A changed input needs the real path evidence.
    if reuse_tree(old, overview, changes["pitch"]):
        counts = {}
        for column, endpoint in (("commit_count", "commits"), ("contributor_count", "contributors")):
            # The retained count can predate the cached tree after a failed measurement.
            if old.get(column) is None or (column == "commit_count" and old.get("lineage_error")):
                counts[column] = api.count(name, endpoint)
        if counts:
            changes["tree"] = counts
    else:
        changes["tree"] = measure("tree", timestamp, collect_tree)

    row = {**old, **overview, **changes["pitch"], **changes.get("tree", {})}
    changes["vitality"] = measure("vitality", timestamp,
                                  lambda: history_fields(history, row, since, now.date()))
    changes["owner"] = measure("owner", timestamp, lambda: api.owner(name))
    changes["scores"] = scores
    return changes, pitch


def add_candidates(index, nodes):
    for node in nodes:
        row = signals.upstream_fields(node)
        if row:
            name = signals.repo_name(row["display_name"])
            index.setdefault(name.split("/")[1], {})[name] = row


def batch_upstreams(graph, overviews, index):
    basenames = {}
    for name, overview in overviews.items():
        if overview.get("overview_error"):
            continue
        basename = name.split("/")[1]
        actual = signals.repo_name(overview.get("display_name"))
        if actual == name or (actual is None and overview.get("github_repo_id") is not None):
            index.setdefault(basename, {})[name] = overview
            if not overview["is_fork"] and signals.searchable_basename(name):
                basenames[basename] = None
    searches = graph.upstream_searches(list(basenames)) if basenames else {}
    for results in searches.values():
        if not isinstance(results, FetchError):
            add_candidates(index, results)
    return searches


def finish_lineage(name, changes, old, data, history, pitch, candidates, now, *, evidence_error=None):
    row = dict(old)
    for fields in changes.values():
        row.update(fields)
    days = row.get("post_fork_commit_days")
    if not row.get("vitality_error"):
        days = signals.post_create_commit_days(history[0], row["repo_created_at"], now.date())
    lineage = signals.classify_lineage(name, dict(row, post_fork_commit_days=days), data, candidates, pitch, now.date())
    if not evidence_error and row.get("is_fork") == 0:
        if changes.get("pitch", {}).get("pitch_error"):
            evidence_error = "README unavailable for lineage"
        elif changes.get("owner", {}).get("owner_error") and row.get("owner_created_at") is None:
            evidence_error = "owner metadata unavailable"
        elif row.get("head_sha") and changes.get("tree", {}).get("tree_error") and (
                row.get("tree_truncated") is None or row.get("commit_count") is None):
            evidence_error = "tree metadata unavailable"
    kind = lineage["lineage_kind"]
    was_quarantined = old.get("lineage_kind") == "suspected_impersonator"
    if kind in ("suspected_impersonator", "renamed_or_transferred") or (not was_quarantined and kind != "canonical"):
        evidence_error = None
    if evidence_error and old.get("lineage_kind") is not None:
        # Keep the previous measurement in both the database and the row used for credibility.
        lineage = {"lineage_error": evidence_error}
    else:
        lineage.update(post_fork_commit_days=days, lineage_checked_at=now.isoformat(), lineage_error=evidence_error)
    changes["lineage"] = lineage
    row.update(lineage)
    flags, penalty = signals.credibility(row, now.date())
    row["star_farm_penalty"] = penalty
    changes["scores"].update(caution_flags_json=flags, star_farm_penalty=penalty,
                             readiness_score=signals.readiness_score(row))


def fetch_subjects(api, name, overview, paths):
    if paths is None:
        paths, tree_stats = api.tree(name, overview)
        if tree_stats.get("tree_truncated"):
            raise FetchError("tree truncated")
    stubs = subjects.discover_tree_subjects(name, paths)
    by_path = {stub["manifest_path"]: stub for stub in stubs}
    result = []
    for path in subjects.fetch_subject_paths_for_repo(stubs):
        body = api.manifest(name, overview["head_sha"], path)
        text = body[:subjects.MAX_MANIFEST_BYTES + 1].decode("utf-8", "replace")
        result.append(subjects.parse_subject_manifest(by_path[path], text))
    return result


def save_subjects(db, name, sha, rows, timestamp):
    # Retire obsolete hints only after every manifest has been read successfully.
    db.execute("""DELETE FROM subject_relations WHERE provenance='detected_pointer'
                  AND source_key IN (SELECT subject_key FROM repo_subjects WHERE repo_norm=?)""", (name,))
    signals.replace_repo_subjects(db, name, sha, rows, timestamp)
    for row in rows:
        for edge in row["relations"]:
            signals.upsert_subject_relation(db, **edge, now=timestamp)


def enrich(db, api, targets, previous, settings, stack, now, generation, snapshot, *,
           allow_followup=True, subjects_remaining=None):
    remaining = settings["signals.subjects_cap"] if subjects_remaining is None else subjects_remaining
    graph = signals.GraphQL(api.graphql)
    since = now - timedelta(days=settings["signals.vitality_window_days"])
    names = list(targets)
    index, followup = {}, {}
    for name, row in previous.items():
        if signals.repo_name(name) and not row.get("overview_error") and row.get("overview_checked_at"):
            index.setdefault(name.split("/")[1], {})[name] = row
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
        searches = batch_upstreams(graph, overviews, index)
        ref_errors = set()

        trees = {}

        def save(name, changes, pitch, refs):
            nonlocal remaining
            paths = trees.pop(name, None)
            discovered = None
            if not changes["overview"].get("overview_error"):
                basename = name.split("/")[1]
                candidates = dict(index.get(basename, {}))
                for ref in refs:
                    match = index.get(ref.split("/")[1], {}).get(ref)
                    if match:
                        candidates[ref] = match
                error = None
                if isinstance(searches.get(basename), FetchError):
                    error = "upstream search unavailable"
                elif ref_errors.intersection(refs):
                    error = "upstream reference unavailable"
                tree = changes.get("tree", {})
                count_failed = "commit_count" in tree and tree["commit_count"] is None
                if count_failed and changes["overview"]["is_fork"] == 0:
                    error = error or "commit count unavailable"
                finish_lineage(name, changes, previous.get(name, {}), data[name],
                               histories.get(name, ([], False)), pitch, candidates.values(), now, evidence_error=error)
                # Classify with the actual measurement, but never erase a known count on failure.
                if count_failed and previous.get(name, {}).get("commit_count") is not None:
                    tree["commit_count"] = previous[name]["commit_count"]
                canonical = changes["lineage"].get("canonical_repo")
                known = previous.get(canonical, {})
                if (allow_followup and canonical and canonical not in targets and len(followup) < 40
                        and (known.get("overview_error") or known.get("display_name") is None)):
                    followup[canonical] = {}
                old = previous.get(name, {})
                kind = changes["lineage"].get("lineage_kind", old.get("lineage_kind"))
                sha = changes["overview"].get("head_sha")
                if (settings["signals.subjects_cap"] and sha and sha != old.get("subjects_head_sha")
                        and kind != "suspected_impersonator"):
                    try:
                        if tree.get("tree_error"):
                            raise FetchError("tree unavailable")
                        if tree.get("tree_truncated", old.get("tree_truncated")):
                            raise FetchError("tree truncated")
                        if remaining:
                            remaining -= 1
                            discovered = fetch_subjects(api, name, changes["overview"], paths)
                    except (FetchError, OSError, HTTPException, ValueError, TypeError, KeyError) as exc:
                        changes["subjects"] = {"subjects_error": str(exc) if isinstance(exc, FetchError)
                                               else "subject manifests unavailable"}
            with db:
                db.execute("BEGIN IMMEDIATE")
                for family, values in changes.items():
                    signals.upsert_family(db, name, family, values)
                if discovered is not None:
                    save_subjects(db, name, sha, discovered, now.isoformat())
                if name in snapshot:
                    signals.record_weekly(db, generation, [name], now.isoformat())
            return any(values.get(family + "_error") for family, values in changes.items())

        # Commit completed repos immediately. Only unresolved attributions need a second batch.
        pending, missing = [], {}
        for name in batch:
            overview = overviews[name]
            changes, pitch = enrich_repo(api, name, targets[name], previous.get(name, {}), data[name],
                                         overview, histories.get(name, ([], False)), stack, since, now, trees)
            refs = []
            if overview.get("is_fork") == 0 and signals.repo_name(overview.get("display_name")) in (None, name):
                refs = list(signals.attributions(name, overview["description_text"], pitch))
            unresolved = [ref for ref in refs if ref not in index.get(ref.split("/")[1], {})]
            if unresolved:
                missing.update(dict.fromkeys(unresolved))
                pending.append((name, changes, pitch, refs))
            else:
                failed += save(name, changes, pitch, refs)
        references = list(missing)
        for offset in range(0, len(references), signals.BATCH_SIZE):
            chunk = references[offset:offset + signals.BATCH_SIZE]
            results = graph.batch(dict.fromkeys(chunk, signals.UPSTREAM_REF))
            ref_errors.update(ref for ref, result in results.items()
                              if isinstance(result, FetchError) and result.status != "not_found")
            add_candidates(index, results.values())
        for item in pending:
            failed += save(*item)
    if followup:
        failed += enrich(db, api, followup, previous, settings, stack, now, generation,
                         snapshot=set(), allow_followup=False, subjects_remaining=remaining)
    return failed


def run_rubric(radar, args):
    settings = radar.SETTINGS
    cap = args.top if args.command == "rubric" and args.top is not None else settings["signals.rubric_cap"]
    if args.dry_run:
        print(f"Dry run, up to {cap} rubric scores.")
        return 0
    rows = signals.read_repo_signals_map(radar.SIGNALS_DB_FILE)
    marks = radar.resolve_all_marks(radar.load_outcomes())
    evidence = sanity.make_evidence(marks, rows)
    eligible = {key: row for key, row in rows.items()
                if not row.get("overview_error") and rubric._body(row).strip()
                and sanity.is_eligible_positive(key, evidence=evidence)}
    scored_before = {key: row for key, row in eligible.items() if row["rubric_total"] is not None}
    unmarked_keys = {key for key in scored_before if evidence.match(key) not in marks}
    pending = [key for key, row in eligible.items()
               if key not in scored_before or row["rubric_pitch_sha256"] != row["readme_pitch_sha256"]]
    pending.sort(key=lambda key: (bool(eligible[key].get("rubric_error")), key))
    candidates = {key: eligible[key] for key in pending[:cap]}
    if not candidates:
        print("No pending rubric scores.")
        return 0
    changed = {key for key, row in candidates.items() if key in scored_before
               and row["pitch_similarity"] is not None and row["pitch_similarity"] < 0.955}
    anchors = rubric.select_anchors(candidates, scored_before, unmarked_keys)
    updates, stats = rubric.score_batch(candidates, scorer=rubric.RubricScorer(settings),
                                        anchors=anchors, prior_scores=scored_before, changed_keys=changed)
    stamp = datetime.now(timezone.utc).isoformat()
    with closing(signals.open_writer(radar.SIGNALS_DB_FILE)) as db, db:
        for key, fields in updates.items():
            signals.upsert_family(db, key, "rubric", dict(fields, rubric_checked_at=stamp,
                                  rubric_pitch_sha256=candidates[key]["readme_pitch_sha256"], rubric_error=None))
        for key, error in stats["errors"].items():
            signals.upsert_family(db, key, "rubric", {"rubric_error": error})
    print(f"Scored {len(updates)} repositories, {len(stats['errors'])} with errors.")
    return 0


def run(args):
    radar = load_radar(args.settings, args.mode)
    settings = radar.SETTINGS
    if args.command == "rubric":
        return run_rubric(radar, args)
    scorer = radar._load_score_module()
    if scorer is None:
        raise SettingsError("signals requires the stack scorer")
    path = settings["scoring.stack_path"]
    try:
        stack = scorer.load_stack(path, strict=bool(path))
    except (ValueError, OSError, radar.SettingsError) as exc:
        raise SettingsError(f"scoring.stack_path: {exc}") from exc

    queue_limit = args.queue_limit if args.backfill_queue else None
    verified = ([], "queue-backfill") if args.backfill_queue else committed(radar, args.from_latest)
    if verified is None:
        print(f"No verified committed {args.mode} generation available, skipping signals.")
        return 0
    rows, generation = verified
    top = args.top if args.top is not None else settings["signals.daily_top"]
    now = datetime.now(timezone.utc)
    # Even opening a WAL database in read-only mode can create -shm files.
    if args.dry_run:
        targets, _ = select_targets(radar, rows, {}, top, queue_limit=queue_limit)
        print(f"Dry run for {generation}, up to {len(targets)} targets before freshness checks.")
        return 0

    with closing(signals.open_writer(radar.SIGNALS_DB_FILE)) as db:
        previous = signals.load_previous(db, stale_after_days=settings["signals.stale_after_days"], as_of=now)
        targets, snapshot = select_targets(radar, rows, previous, top, queue_limit=queue_limit)
        if not targets:
            print("No eligible repositories.")
            report_due(radar)
            return run_rubric(radar, args) if settings["signals.rubric_enabled"] else 0
        api = GitHub(github_token(), radar.USER_AGENT)
        # Keep requests visible to the replay harness while scoping redirect policy to this run.
        previous_opener = urllib.request._opener
        try:
            urllib.request.install_opener(build_opener(SafeRedirect()))
            failed = enrich(db, api, targets, previous, settings, stack, now, generation, snapshot)
        finally:
            urllib.request.install_opener(previous_opener)
    print(f"Processed {len(targets)} repositories for {generation}, {failed} with errors.")
    report_due(radar)
    return run_rubric(radar, args) if settings["signals.rubric_enabled"] else 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["enrich", "rubric"])
    parser.add_argument("--settings", required=True)
    parser.add_argument("--mode", choices=["daily", "weekly"], default="daily")
    parser.add_argument("--top", type=int)
    parser.add_argument("--from-latest", action="store_true")
    parser.add_argument("--backfill-queue", action="store_true")
    parser.add_argument("--queue-limit", type=int, default=200)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    if not 0 <= args.queue_limit <= 5000:
        parser.error("--queue-limit must be between 0 and 5000")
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
