#!/usr/bin/env python3
"""GitRadar Studio: one local page for the daily finds, your ideas and the library.

    gitradar-studio.py serve [--port N] --settings PATH   serve the page on 127.0.0.1
    gitradar-studio.py data --settings PATH               print the page's data as JSON

Everything the page shows is read live from the files GitRadar already keeps: the daily radar
run, the run folders, the library pages, the idea briefs and the settings. Nothing is invented;
a value that is not there is sent as null and the page says "unknown".

What the page writes, and where:
  - a mark on a find goes through the radar's own outcome recorder (the file `mark` uses);
  - everything else the owner arranges (idea order and status, notes, collections, saved
    searches, read notifications, the page's own preferences) goes to one private studio file
    (`studio.state_path`, mode 600).

The server answers on the loopback address only. Every write needs the token the page was
served with, and every request must name this server as its host, so another web page open
in the same browser cannot write through it.
"""

import hashlib
import io
import html
import importlib.util
import json
import math
import os
import re
import secrets
import sqlite3
import sys
import tempfile
import threading
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

SCRIPT_NAME = os.path.basename(__file__)
_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_RADAR_SCRIPT = os.path.join(_SCRIPT_DIR, "gitradar-discover.py")
WEB_DIR = os.path.normpath(os.path.join(_SCRIPT_DIR, "..", "studio", "web"))
ASSET_DIR = os.path.normpath(os.path.join(_SCRIPT_DIR, "..", "studio", "assets"))

# Studio and Index can also be loaded by filename outside the scripts directory.
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import gitradar_dreaming as dreaming
import gitradar_map as landscape
import gitradar_sanity as sanity
from gitradar_display import DisplayData, cache_path, install_summary, verdict_metadata
from gitradar_local_installs import scan_local_installs, write_installs_cache
from gitradar_signals_core import alias_map, resolve_library_repo


RUN_HISTORY_DAYS = 40
LIBRARY_LOADED = 600
STATE_MAX_BYTES = 4_000_000
BODY_MAX_BYTES = 4_000_000
ACTION_INTENTS = ("adoption_spike", "compare_against_existing", "send_to_review_queue")
HANDOFF_INTENTS = ("build", *ACTION_INTENTS)
ACTION_STATUSES = ("open", "done")
ACTION_MAX = 500
REGION_MAX = 300
DISMISSAL_MAX = 500
ACTION_NOTE_MAX_CHARS = 1000
COMPARISON_RELATIONS = ("competes_with", "supersedes", "complements")
COMPARISON_MAX = 500
RATIONALE_MAX_CHARS = 2000

# A repo has at most one verdict, and three toggles that say nothing about it. These are the names the
# page sends, and the recorder's states they are written as.
VERDICT_TO_STATE = {"useful": "useful", "notforme": "irrelevant"}
TOGGLE_TO_STATE = {"want": "investigate", "tried": "tried", "known": "already-known"}

REPO_NAME = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
DOT_NAMES = (".", "..")
DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class StudioError(Exception):
    """A request the studio refuses, with the HTTP status to answer it with."""

    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def load_radar_module():
    """Import the radar script with its settings checked (it reads --settings from sys.argv)."""
    spec = importlib.util.spec_from_file_location("gitradar_discover_for_studio", _RADAR_SCRIPT)
    if spec is None or spec.loader is None:
        raise SystemExit(f"{SCRIPT_NAME}: cannot load the radar script at {_RADAR_SCRIPT}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def read_text(path):
    with open(path, encoding="utf-8", errors="replace") as handle:
        return handle.read()


def read_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return default


def tidy(text):
    """The page's house style: no long dashes."""
    if not isinstance(text, str):
        return text
    return text.replace(" \u2014 ", ", ").replace("\u2014", ", ").replace("\u2013", "-")


# ── The daily radar ───────────────────────────────────────────────────────

RUN_HEAD = re.compile(r"\*\*GitHub Radar\*\* · (\d\d)/(\d\d)/(\d{4}) (\d\d:\d\d)")
RUN_COUNTS = re.compile(r"(\d+) repos · (?:(\d+) listed · )?(\d+) scored · (.*)")
RUN_CACHE = re.compile(r"\*\*Cache:\*\* (\d+) repos cached · (\d+) new API finds · (\d+) from trending")


def scan_head(lines):
    head = {}
    for line in lines:
        m = RUN_HEAD.match(line)
        if m:
            head["time"] = m.group(4)
        m = RUN_COUNTS.match(line)
        if m:
            head["repos"] = int(m.group(1))
            head["listed"] = int(m.group(2) or m.group(1))
            head["classes"] = {k: int(v) for v, k in re.findall(r"(\d+) ([A-Z/]+)", m.group(4))}
        m = RUN_CACHE.match(line)
        if m:
            head["cached"], head["newApi"], head["trending"] = map(int, m.groups())
    return head


def parse_repo_list(path, limit=None, *, snapshot=None):
    """A run's repo list file: (header counts, rows in the order the run listed them)."""
    rows, current, head_lines = [], None, []
    with (open(path, encoding="utf-8", errors="replace") if snapshot is None else
          io.StringIO(snapshot.decode("utf-8", errors="replace"))) as handle:
        for number, line in enumerate(handle):
            if number < 5:
                head_lines.append(line)
            if line.startswith("[NEW "):
                line = re.sub(r"^\[NEW (?:FIND|ACTIVITY)\]\s+", "", line)
            if line.startswith("[REPO] "):
                if limit and len(rows) >= limit:
                    break
                parts = [p.strip() for p in line[7:].split(" | ")]
                fields = {}
                for part in parts[1:]:
                    if ":" in part:
                        key, value = part.split(":", 1)
                        fields[key] = value
                stars = fields.get("stars") or ""
                try:
                    score = float(fields["score"]) if fields.get("score") else None
                except ValueError:
                    score = None
                current = {"full_name": parts[0], "stars": int(stars) if stars.isdigit() else None,
                           "language": fields.get("lang") or None,
                           "classification": fields.get("classification"), "score": score,
                           "html_url": "https://github.com/" + parts[0], "description": "", "why": None}
                rows.append(current)
            elif current is not None and line.startswith("  Description:"):
                current["description"] = line.split(":", 1)[1].strip()
            elif current is not None and line.startswith("  Why it matters:"):
                current["why"] = line.split(":", 1)[1].strip()
                current["why_enriched"] = bool(current["why"] and not re.search(
                    r"\(score -?[0-9.]+, [A-Z/]+\)$", current["why"]))
    return scan_head(head_lines), rows


def run_files(folder, prefix, *suffixes):
    for stem in dict.fromkeys((prefix, "github-radar", "gitradar")):
        for suffix in suffixes:
            path = os.path.join(folder, f"{stem}-{suffix}")
            if os.path.isfile(path):
                yield path


def run_file(folder, prefix, *suffixes):
    return next(run_files(folder, prefix, *suffixes), None)


def run_list_file(folder, prefix="github-radar"):
    for path in run_files(folder, prefix, "repos-daily.txt", "repos.txt"):
        try:
            with open(path, encoding="utf-8", errors="replace") as handle:
                if "(WEEKLY)" not in handle.readline().upper():
                    return path
        except OSError:
            continue
    return None


def _daily_settings(radar):
    path = radar.SETTINGS.get("studio.radar_settings_path")
    if not path:
        return None
    try:
        return radar.load_settings(path)
    except radar.SettingsError:
        return None


def projected_scores(radar, folder, prefix, day, radar_settings=None):
    """Read-only view of a fully reproducible, pre-scaling daily generation.

    No reconstruction from list-only history. The first new-scale scan fails
    the old-score check and uses its actual published values instead.
    """
    try:
        manifest = read_json(os.path.join(folder, prefix + "-manifest-daily.json"))
        if not manifest or manifest.get("status") != "complete" or manifest.get("partial"):
            return None
        listing = run_list_file(folder, prefix)
        if not listing or manifest["repos_text"] != os.path.basename(listing):
            return None
        with open(listing, "rb") as handle:
            report = handle.read()
        if hashlib.sha256(report).hexdigest() != manifest["repos_text_sha256"]:
            return None
        saved = parse_repo_list(listing, snapshot=report)[1]
        if not all(REPO_NAME.fullmatch(f["full_name"]) for f in saved):
            return None
        with open(os.path.join(radar.DATA_DIR, "discoveries-daily.json"), "rb") as handle:
            raw = handle.read()
        if hashlib.sha256(raw).hexdigest() != manifest["discoveries_sha256"]:
            return None
        doc = json.loads(raw)
        when = datetime.fromisoformat(doc["collected_at"].replace("Z", "+00:00"))
        if (when.tzinfo is None or when.date().isoformat() != day or manifest["date"] != day
                or doc["mode"] != "daily" or manifest["mode"] != "daily"
                or doc["collected_at"] != manifest["collected_at"]
                or len(doc["repos"]) != manifest["repos_found"] or len(saved) != manifest["repos_listed"]):
            return None
        details = {row["full_name"]: row for row in _snapshot_finds(doc)[1]}
        if radar_settings is None:
            radar_settings = _daily_settings(radar) or radar.SETTINGS
        if radar_settings.get("scoring.engine") != "stack":
            return None
        stack_path = radar_settings.get("scoring.stack_path") or radar.SETTINGS.get("scoring.stack_path")
        scorer = radar._load_score_module()
        stack = scorer.load_stack(stack_path, strict=True) if stack_path else scorer.load_stack()
        ceiling = scorer.stack_ceiling(stack)
        if ceiling <= 100:
            return None
        required = {"stars", "created_at", "language", "topics", "description", "license"}
        projected = {}
        for repo in doc["repos"]:
            if repo["score_source"] != "config/stack.json" or not required.issubset(repo):
                return None
            points = scorer.raw_score(repo, stack, as_of=when)
            old = round(max(0.0, min(100.0, points)), 2)
            score = round(scorer.scale_score(points, ceiling), 2)
            label = scorer.classify_repo(score)
            if repo["score"] != old or repo["classification"] != label:
                return None
            if label != "NOISE":
                projected[repo["full_name"]] = (old, label, score)
        if set(projected) != {f["full_name"] for f in saved} or len(projected) != len(saved):
            return None
        result = []
        for row in saved:
            old, label, score = projected[row["full_name"]]
            detail = details[row["full_name"]]
            if any(f["score"] != old or f["classification"] != label for f in (row, detail)):
                return None
            result.append(dict(detail, score=score, original_score=old, why_enriched=False,
                               why=f"{radar.CLASSIFICATION_REASONS[label]} (score {score:.2f}, {label})"))
        if any(f["score"] != f["original_score"] for f in result):
            return sorted(result, key=lambda f: -f["score"])
    except (OSError, KeyError, TypeError, ValueError, AttributeError, ArithmeticError):
        pass  # Unavailable or incomplete evidence: keep the original scan.
    return None


def todays_finds(data_dir):
    """The latest daily run's best finds, from the radar's own discoveries file."""
    return _snapshot_finds(read_json(os.path.join(data_dir, "discoveries-daily.json"), {}) or {})


def canonical_scorer(radar, settings):
    if settings.get("scoring.engine") != "stack":
        return None
    try:
        scorer = radar._load_score_module()
        path = settings.get("scoring.stack_path")
        stack = scorer.load_stack(path, strict=True) if path else scorer.load_stack()
        ceiling = scorer.stack_ceiling(stack)
    except (OSError, ValueError, KeyError, AttributeError, TypeError):
        return None

    def score_card(card):
        try:
            created = card["created"] + "T00:00:00Z" if card["created"] else ""
            repo = dict(card, created_at=created, pushed_at=card["pushed"])
            score = round(scorer.scale_score(scorer.raw_score(repo, stack), ceiling), 2)
            label = scorer.classify_repo(score)
            why = f"{radar.CLASSIFICATION_REASONS[label]} (score {score:.2f}, {label})"
            return dict(score=score, classification=label, why=why, why_enriched=False)
        except (KeyError, TypeError, ValueError, ArithmeticError, AttributeError):
            return {}

    return score_card


def canonicalize_finds(finds, display, scorer_fn):
    native = {}
    aliases = {}
    for day in sorted(finds, reverse=True):
        for row in finds[day]:
            native.setdefault(row["full_name"].lower(), row)
    for old, canonical in alias_map(display.signals).items():
        aliases.setdefault(canonical, set()).add(old)

    for day, rows in finds.items():
        cards = {}
        for row in rows:
            card = display.canonical_row(row, native, scorer_fn)
            key = card["full_name"].lower()
            if key not in cards:
                cards[key] = dict(card)
                continue
            for item in card.get("replaced_repos", []):
                replaced = cards[key].setdefault("replaced_repos", [])
                if not any(old["full_name"].lower() == item["full_name"].lower() for old in replaced):
                    replaced.append(item)
        finds[day] = list(cards.values())
    return {name: sorted(old) for name, old in aliases.items()}



def _snapshot_finds(doc):
    repos = [r for r in doc.get("repos") or [] if isinstance(r, dict) and r.get("full_name")]
    day = (doc.get("collected_at") or "")[:10] or None
    repos.sort(key=lambda r: -(r.get("score") or 0))
    finds = []
    for r in repos:
        finds.append({
            "full_name": r["full_name"], "description": tidy(r.get("description") or ""),
            "stars": r.get("stars"), "forks": r.get("forks"), "language": r.get("language"),
            "topics": r.get("topics") or [], "created": (r.get("created_at") or "")[:10],
            "pushed": (r.get("pushed_at") or "")[:10], "issues": r.get("open_issues"),
            "license": r.get("license"), "html_url": r.get("html_url"),
            "classification": r.get("classification"), "score": r.get("score"),
            "why": tidy(r.get("why")), "why_enriched": bool(r.get("why_enriched") or r.get("judge_model"))})
    return day, finds, len(repos)


def run_days(output_dir):
    try:
        days = []
        for d in os.listdir(output_dir):
            if DAY.fullmatch(d):
                try:
                    date.fromisoformat(d)
                except ValueError:
                    continue
                days.append(d)
        return sorted(days)
    except OSError:
        return []


def run_record(output_dir, day, prefix="github-radar"):
    folder = os.path.join(output_dir, day)
    record = {"date": day, "state": "missing"}
    if not os.path.isdir(folder):
        return record
    listing = run_list_file(folder, prefix)
    started = None
    for name in sorted(os.listdir(folder)):
        m = re.fullmatch(rf"(?:{re.escape(prefix)}|github-radar|gitradar)-{day}-(\d\d)(\d\d)\.html", name)
        if m:
            started = f"{m.group(1)}:{m.group(2)}"
    if listing:
        with open(listing, encoding="utf-8", errors="replace") as handle:
            head = scan_head([handle.readline() for _ in range(5)])
        record.update(state="ok", started=started, **head)
    else:
        record.update(state="no-list", started=started)
    manifest_path = run_file(folder, prefix, "manifest-daily.json")
    manifest = read_json(manifest_path) if manifest_path else None
    if isinstance(manifest, dict):
        budget = manifest.get("search_budget") or {}
        record.update(status=manifest.get("status"), partial=manifest.get("partial"),
                      finished=(manifest.get("collected_at") or "")[11:16] or None,
                      searchUsed=budget.get("used"), searchCap=budget.get("cap"))
        if manifest.get("partial"):
            record["state"] = "partial"
    return record


# ── The weekly score ──────────────────────────────────────────────────────

EXAM_LINE = re.compile(r"^IDEAS \S+: (\d+)/(\d+) .*\(bar (\d+)\)", re.M)


def read_score(path):
    """The weekly exam's score and its history.

    ``path`` is either a JSON file (``found``, ``out_of``, ``bar``, optional ``source`` and ``history``)
    or the folder the weekly exam writes ``exam-YYYYMMDD.log`` into; each log's IDEAS line is one week.
    """
    unknown = {"latest": None, "outOf": None, "pass_": None, "history": [],
               "source": "No exam result is set (studio.score_path)."}
    if not path:
        return unknown
    if os.path.isdir(path):
        history = []
        for name in sorted(os.listdir(path)):
            m = re.match(r"^exam-(\d{4})(\d\d)(\d\d)\.log$", name)
            if not m:
                continue
            try:
                found = EXAM_LINE.search(read_text(os.path.join(path, name)))
            except OSError:
                continue
            if found:
                history.append({"date": f"{m.group(1)}-{m.group(2)}-{m.group(3)}", "found": int(found.group(1)),
                                "out_of": int(found.group(2)), "bar": int(found.group(3))})
        if not history:
            return dict(unknown, source="The weekly exam has not written a result yet.")
        last = history[-1]
        return {"latest": last["found"], "outOf": last["out_of"], "pass_": last["bar"], "history": history,
                "source": f"The weekly exam of {last['date']}"}
    doc = read_json(path)
    if isinstance(doc, dict) and all(isinstance(doc.get(k), int) for k in ("found", "out_of", "bar")):
        return {"latest": doc["found"], "outOf": doc["out_of"], "pass_": doc["bar"],
                "history": [h for h in doc.get("history") or [] if isinstance(h, dict)],
                "source": doc.get("source") or "The exam result file"}
    return dict(unknown, source="The exam result could not be read.")


# ── The library ───────────────────────────────────────────────────────────

FRONT = re.compile(r"---\n(.*?)\n---\n(.*)", re.S)


def _page_parts(text):
    fields, body = {}, text
    m = FRONT.match(text)
    if m:
        body = m.group(2)
        for line in m.group(1).split("\n"):
            mm = re.match(r"^([a-z_]+):\s*(.*)$", line)
            if not mm:
                continue
            key, value = mm.group(1), mm.group(2).strip()
            if value.startswith("[") and value.endswith("]"):
                value = [x.strip().strip("\"'") for x in value[1:-1].split(",") if x.strip()]
            else:
                value = value.strip('"')
            fields[key] = value
    return fields, body


def _page_header(library_dir, filename):
    try:
        with open(os.path.join(library_dir, filename), "rb") as page:
            return page.read(4096).decode("utf-8", "replace").replace("\r\n", "\n")
    except OSError:
        return ""


def _header_repo(head):
    fields, _ = _page_parts(head)
    return resolve_library_repo(fields)


def parse_page(library_dir, filename):
    text = read_text(os.path.join(library_dir, filename))
    fields, body = _page_parts(text)
    desc = ""
    for para in re.split(r"\n\s*\n", body):
        p = para.strip()
        if not p or p.startswith(("#", "**Classification", "|", ">", "**Why it matters")):
            continue
        desc = re.sub(r"\s+", " ", re.sub(r"\[\[([^\]|]+)\|?([^\]]*)\]\]",
                                          lambda x: x.group(2) or x.group(1), p))
        break
    why = fields.get("why_it_matters") or ""
    mw = re.search(r"\*\*Why it matters:\*\*\s*(.+)", body)
    if not why and mw:
        why = mw.group(1).strip()
    score = re.search(r"\*\*Score:\*\*\s*([\d.]+)", body)
    try:
        stars = int(str(fields.get("stars")).replace(",", ""))
    except ValueError:
        stars = None
    merged = fields.get("merged_from")
    return {"repo": resolve_library_repo(fields), "file": filename, "slug": filename[:-3],
            "title": tidy(fields.get("title") or filename[:-3]),
            "created": fields.get("created"), "updated": fields.get("updated"),
            "tags": fields["tags"] if isinstance(fields.get("tags"), list) else [],
            "stars": stars, "language": fields.get("language") or None,
            "classification": (fields.get("classification") or "").upper() or None,
            "status": fields.get("adoption_status") or None, "url": fields.get("upstream_url") or None,
            "why": tidy(why), "desc": tidy(desc[:420]),
            "summary_source": fields.get("summary_source") or None, "has_research": "## Research \u2014" in body,
            "score": float(score.group(1)) if score else None,
            "merged_from": merged if isinstance(merged, list) else [], "lines": text.count("\n")}


def page_updated(head):
    m = re.search(r"^updated:\s*(\S+)", head[:600], re.M)
    return m.group(1) if m else ""


def _map_number(value):
    return type(value) in (int, float) and math.isfinite(value)


def _map_strings(values):
    return isinstance(values, list) and all(isinstance(value, str) for value in values)


_SURROGATE = re.compile(r"[\ud800-\udfff]")


def _has_surrogate(value):
    # Escaped lone surrogates survive json.loads but cannot be sent as UTF-8.
    if isinstance(value, str):
        return bool(_SURROGATE.search(value))
    if isinstance(value, list):
        return any(_has_surrogate(item) for item in value)
    if isinstance(value, dict):
        return any(_has_surrogate(key) or _has_surrogate(item) for key, item in value.items())
    return False


def _valid_dreams(doc):
    if not isinstance(doc, dict) or not isinstance(doc.get("proposals"), list) or _has_surrogate(doc):
        return False
    for proposal in doc["proposals"]:
        if not isinstance(proposal, dict) or not _map_strings(proposal.get("region_labels")):
            return False
        if not all(isinstance(proposal.get(key), str) for key in ("id", "title", "pitch", "gap", "provenance")):
            return False
        blocks = proposal.get("building_blocks")
        if not isinstance(blocks, list) or not blocks:
            return False
        for block in blocks:
            if not isinstance(block, dict) or not isinstance(block.get("repo"), str):
                return False
            if not all(isinstance(block.get(key, ""), str) for key in ("title", "desc", "role")):
                return False
    return True


def _map_groups(levels):
    indexed = []
    for level in levels:
        if (not isinstance(level, dict) or type(level.get("count")) is not int
                or not isinstance(level.get("groups"), list) or not level["groups"]):
            return None
        sims = level.get("region_sims", {})
        if not isinstance(sims, dict) or not all(isinstance(k, str) and _map_number(v) for k, v in sims.items()):
            return None
        groups = {}
        for group in level["groups"]:
            if (not isinstance(group, dict) or type(group.get("id")) is not int
                    or group["id"] < 0 or group["id"] in groups
                    or not isinstance(group.get("medoid"), str)
                    or not _map_strings(group.get("anchors")) or not _map_strings(group.get("words"))):
                return None
            group["members"] = []
            groups[group["id"]] = group
        indexed.append(groups)
    return indexed


def _map_edges(edges, size, endpoints):
    if not isinstance(edges, list):
        return False
    for edge in edges:
        if not isinstance(edge, list) or len(edge) != endpoints + 1 or not _map_number(edge[-1]):
            return False
        if any(type(i) is not int or not 0 <= i < size for i in edge[:-1]):
            return False
    return True


def _index_map(files):
    points, levels, meta = files["data"], files["groups"], files["meta"]
    if not points or not levels or meta is None or not _map_edges(meta.get("twins", []), len(points), 2):
        return None
    if "twin_threshold" in meta and not _map_number(meta["twin_threshold"]):
        return None
    if any(_has_surrogate(part) for part in (points, levels, meta)):
        return None
    groups = _map_groups(levels)
    if not groups:
        return None
    for point in points:
        if (not isinstance(point, dict) or not isinstance(point.get("n"), str)
                or not _map_number(point.get("x")) or not _map_number(point.get("y"))
                or not isinstance(point.get("g"), list) or len(point["g"]) != len(groups)
                or not _map_edges(point.get("nb"), len(points), 1)):
            return None
        for level, ident in zip(groups, point["g"]):
            if type(ident) is not int or ident not in level:
                return None
            level[ident]["members"].append(point["n"])

    names = [p["n"].lower() for p in points]
    edges = {name: sorted(((names[i], sim) for i, sim in p["nb"]), key=lambda row: -row[1])
             for name, p in zip(names, points)}
    return dict(data=points, groups=levels, meta=meta, edges=edges)


class MapCache:
    """Cache the immutable graph. Names, signals and proposals have independent lifetimes."""

    def __init__(self):
        self.lock = threading.Lock()
        self.key = self.value = None

    @staticmethod
    def _key(folder):
        stats = [os.stat(os.path.join(folder, f"map-{part}.json")) for part in ("data", "groups", "meta")]
        return folder, tuple((s.st_mtime_ns, s.st_size) for s in stats)

    def get(self, folder):
        with self.lock:
            try:
                key = self._key(folder)
                if key != self.key:
                    value = _index_map(landscape.read_map_artifacts(folder))
                    # A rebuild can replace the files separately while they are being read.
                    if key != self._key(folder):
                        return None
                    self.key, self.value = key, value
                return self.value
            except (OSError, RecursionError, OverflowError):
                return None


def _map_neighbors(files, keys, signals):
    # Resolve renames and quarantine against today's signals, even on a cache hit.
    aliases = landscape._aliases(signals)
    edges = files["edges"]
    moved = {target: edges[old] for old, target in aliases.items() if old in edges}
    rejected = set()
    quarantine = [key for key, row in signals.items() if row.get("lineage_kind") == sanity.QUARANTINE]
    if quarantine:
        evidence = sanity.make_evidence({}, signals, aliases)
        for key in quarantine:
            rejected.update(aliases.get(name, name) for name in evidence.identities(key))
    result = {}
    for name in keys:
        key = name.lower()
        target = aliases.get(key, key)
        if target in rejected:
            continue
        seen, rows = {target}, []
        for other, sim in edges.get(target, moved.get(target, ())):
            canonical = aliases.get(other, other)
            if canonical in seen or canonical in rejected:
                continue
            seen.add(canonical)
            rows.append(dict(name=canonical, sim=sim))
            if len(rows) == 3:
                break
        if rows:
            result[key] = rows
    return result


def _matched_levels(files, names, aliases):
    levels = landscape.match_custom_region_names(files["groups"] or [], names, aliases=aliases)
    # Members are needed for matching only. The browser already has point assignments.
    for level in levels:
        for group in level["groups"]:
            group.pop("members", None)
    return without_notes(levels)


class LibraryCache:
    """The library pages, re-read only when the folder changes (15,000 pages take seconds)."""

    def __init__(self):
        self.lock = threading.Lock()
        self.key = None
        self.value = None

    def get(self, library_dir, wanted_names):
        try:
            stamp = os.stat(library_dir).st_mtime_ns
        except (OSError, TypeError):
            return {"pages": [], "total": 0, "duplicates": [], "index": {}}
        key = (library_dir, stamp, tuple(sorted(wanted_names)))
        with self.lock:
            if self.key == key:
                return self.value
            files = sorted(f for f in os.listdir(library_dir) if f.endswith(".md") and f != "index.md")
            by_lower = {}
            for f in files:
                by_lower.setdefault(f.lower(), []).append(f)
            duplicates = [sorted(group) for group in by_lower.values() if len(group) > 1]
            chosen = [f for group in duplicates for f in group]
            unmatched = set()
            for name in wanted_names:
                matches = set(by_lower.get((name + ".md").lower(), []))
                matches.update(by_lower.get((name.replace("/", "-") + ".md").lower(), []))
                chosen.extend(sorted(matches))
                if "/" in name and not any(_header_repo(_page_header(library_dir, f)) == name.lower() for f in matches):
                    unmatched.add(name.lower())
            # Use the same header read for the recent list and non-standard filenames.
            recent, by_repo = [], {}
            for f in files:
                head = _page_header(library_dir, f)
                recent.append((page_updated(head), f))
                repo = _header_repo(head)
                if repo:
                    by_repo.setdefault(repo.lower(), f[:-3])
                if repo in unmatched:
                    chosen.append(f)
            recent.sort(reverse=True)
            chosen += [f for _, f in recent[:LIBRARY_LOADED]]
            seen, pages = set(), []
            for f in chosen:
                if f in seen:
                    continue
                seen.add(f)
                try:
                    pages.append(parse_page(library_dir, f))
                except OSError:
                    continue
            index = {f.lower()[:-3]: f[:-3] for f in files}
            self.key = key
            self.value = {"pages": pages, "total": len(files), "by_repo": by_repo,
                          "duplicates": [[f[:-3] for f in group] for group in duplicates], "index": index}
            return self.value


def library_refreshes(library_dir, since):
    log_path = os.path.join(os.path.dirname(library_dir), "log.md")
    try:
        log = read_text(log_path)
    except OSError:
        return []
    out = []
    for m in re.finditer(r"^## \[(\d{4}-\d\d-\d\d)\] ingest \| (.+)$", log, re.M):
        title = m.group(2).strip()
        if "radar" not in title.lower() or m.group(1) < since:
            continue
        body = log[m.end(): m.end() + 6000]
        following = re.search(r"^## \[", body, re.M)
        body = body[: following.start()] if following else body
        added = re.search(r"(\d+) new repos", title)
        stamp = re.search(r"stamp (\d\d/\d\d/\d{4} \d\d:\d\d)", body)
        skipped = "skipped" in title.lower()
        first = re.search(r"^- (.+)$", body, re.M)
        out.append({"date": m.group(1), "added": int(added.group(1)) if added else 0,
                    "state": "skipped" if skipped else "ok", "title": tidy(re.sub(r"\s+", " ", title)),
                    "stamp": stamp.group(1) if stamp else None,
                    "note": re.sub(r"[`*]", "", first.group(1))[:260] if (first and skipped) else None})
    return out


# ── Idea briefs ───────────────────────────────────────────────────────────

def inline_md(text):
    text = html.escape(text, quote=False)
    text = re.sub(r"`([^`]+)`", r"<code>\1</code>", text)
    text = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", text)
    text = re.sub(r"(?<![*\w])\*([^*\n]+)\*(?!\w)", r"<em>\1</em>", text)
    text = re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)\)",
                  lambda m: f'<a href="{m.group(2)}" target="_blank" rel="noopener">{m.group(1)}</a>', text)
    return text


def markdown_to_html(md):
    """The subset briefs use: headings, paragraphs, lists, tables, emphasis, code, links."""
    out, lines, i = [], md.split("\n"), 0
    while i < len(lines):
        line = lines[i]
        if not line.strip():
            i += 1
            continue
        if line.startswith("```"):
            block = []
            i += 1
            while i < len(lines) and not lines[i].startswith("```"):
                block.append(lines[i])
                i += 1
            out.append("<pre><code>" + html.escape("\n".join(block)) + "</code></pre>")
            i += 1
            continue
        heading = re.match(r"^(#{1,6})\s+(.*)$", line)
        if heading:
            level = len(heading.group(1))
            out.append(f"<h{level}>{inline_md(heading.group(2).strip())}</h{level}>")
            i += 1
            continue
        if line.lstrip().startswith("|"):
            rows = []
            while i < len(lines) and lines[i].lstrip().startswith("|"):
                rows.append([c.strip() for c in lines[i].strip().strip("|").split("|")])
                i += 1
            body = [r for r in rows if not all(re.match(r"^:?-{2,}:?$", c) for c in r if c)]
            if body:
                head, rest = body[0], body[1:]
                out.append("<table><thead><tr>" + "".join(f"<th>{inline_md(c)}</th>" for c in head)
                           + "</tr></thead><tbody>" + "".join(
                               "<tr>" + "".join(f"<td>{inline_md(c)}</td>" for c in r) + "</tr>" for r in rest)
                           + "</tbody></table>")
            continue
        listed = re.match(r"^\s*([-*]|\d+\.)\s+", line)
        if listed:
            ordered = listed.group(1)[0].isdigit()
            items = []
            while i < len(lines) and re.match(r"^\s*([-*]|\d+\.)\s+", lines[i]):
                items.append(re.sub(r"^\s*([-*]|\d+\.)\s+", "", lines[i]))
                i += 1
            tag = "ol" if ordered else "ul"
            out.append(f"<{tag}>" + "".join(f"<li>{inline_md(x)}</li>" for x in items) + f"</{tag}>")
            continue
        para = []
        while i < len(lines) and lines[i].strip() and not re.match(r"^(#{1,6}\s|\s*([-*]|\d+\.)\s|\s*\||```)", lines[i]):
            para.append(lines[i].strip())
            i += 1
        out.append("<p>" + inline_md(" ".join(para)) + "</p>")
    return "\n".join(out)


def grab(pattern, text):
    m = re.search(pattern, text, re.S)
    return tidy(re.sub(r"\s+", " ", m.group(1)).strip()) if m else None


def parse_brief(path, rank):
    md = read_text(path)
    filename = os.path.basename(path)
    title_line = re.search(r"^#\s+(.+)$", md, re.M)
    title = tidy(re.split(r"\s+[\u2014-]\s+", title_line.group(1).strip())[0]) if title_line else filename[:-3]
    slug = re.sub(r"^\d+-", "", filename[:-3])
    slug = re.sub(r"-idea$", "", slug)
    ident = slug.split("-", 1)[1] if slug.startswith("hermes-") else slug
    short = title.split(" ", 1)[1] if title.lower().startswith("hermes ") and " " in title else title
    concept = grab(r"## 1\. [^\n]*\n\n(.+?)\n\n", md)
    pitch = None
    if concept:
        first = re.match(r"(.+?\.)(\s|$)", concept)
        pitch = first.group(1) if first else concept
    rec = {
        "id": ident, "rank": rank, "short": short, "title": title,
        "direction": grab(r"\*\*Product direction:\*\*\s*(.+?)\s*\n", md),
        "pitch": pitch, "prepared": grab(r"\*\*Prepared:\*\*\s*(.+?)\n", md),
        "briefStatus": grab(r"\*\*Status:\*\*\s*(.+?)\n", md),
        "problem": grab(r"\*\*Problem:\*\*\s*(.+?)\n\n", md),
        "positioning": grab(r"\*\*Positioning:\*\*\s*(.+?)\n\n", md),
        "concept": concept, "mvp": grab(r"\*\*MVP:\*\*\s*(.+?)\n\n", md) or grab(r"\*\*MVP fallback:\*\*\s*(.+?)\n\n", md),
        "competition": grab(r"## 9\. [^\n]*\n\n(.+?)\n\n", md),
        "risk": grab(r"## 9\. [^\n]*\n\n.+?\n\n(.+?)\n\n", md),
        "effortText": grab(r"\*\*Effort:\*\*\s*(.+?)\s\*\*(?:Go/no-go|Decision)", md),
        "gonogo": grab(r"\*\*(?:Go/no-go|Decision):\*\*\s*(.+?)\n", md),
        "acceptance": grab(r"\nAcceptance:\s*(.+?)\n", md),
        "milestones": [{"when": tidy(a), "what": tidy(b.strip())} for a, b in
                       re.findall(r"^- (Week [^:]+|Spike \d[^:]*|Phase [^:]+|Days? [^:]+):\s*(.+)$", md, re.M)],
        "status": "exploring", "file": filename, "source": filename, "shares": [], "checked": False,
        "evidence": [],
    }
    effort = re.search(r"(\d+\s*(?:to|-)\s*\d+\s*weeks?[^.;\n]*)", rec["effortText"] or "")
    rec["effort"] = tidy(effort.group(1)) if effort else rec["effortText"]
    if not rec["problem"]:
        rec["problem"] = grab(r"## 1\. [^\n]*\n\n.+?\n\n(.+?)\n\n", md)
    body = md.split("## Shared Hermes integration contract")[0]
    body = re.sub(r"```mermaid.*?```", "", body, flags=re.S)
    rec["briefHtml"] = tidy(markdown_to_html(body))
    return rec


def read_ideas(ideas_dir):
    if not ideas_dir:
        return []
    try:
        files = sorted(f for f in os.listdir(ideas_dir) if f.endswith(".md"))
    except OSError:
        return []
    ideas = []
    for rank, filename in enumerate(files, 1):
        try:
            ideas.append(parse_brief(os.path.join(ideas_dir, filename), rank))
        except OSError:
            continue
    ids = {i["id"] for i in ideas}
    for idea in ideas:
        text = " ".join(filter(None, [idea["positioning"], idea["competition"]])).lower()
        idea["shares"] = sorted(other for other in ids if other != idea["id"]
                                and re.search(r"\b" + re.escape(other) + r"\b", text))
    return ideas


# ── The studio file ───────────────────────────────────────────────────────

def atomic_write(path, text):
    folder = os.path.dirname(os.path.abspath(path))
    os.makedirs(folder, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix=".studio-", dir=folder)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.chmod(temp, 0o600)
        os.replace(temp, path)
    except BaseException:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise


def _valid_target_id(item):
    if not isinstance(item, str) or len(item) > 120:
        return False
    if REPO_NAME.fullmatch(item):
        return all(part not in DOT_NAMES for part in item.split("/"))
    slug = item.removeprefix("page:")
    return slug not in DOT_NAMES and bool(re.fullmatch(r"[A-Za-z0-9_.-]+", slug))


def _action_fields(body):
    intent, target = body.get("intent"), body.get("target")
    peers, idea = body.get("peers", []), body.get("idea_id")
    status, file_task = body.get("status", "open"), body.get("file_with_agent", False)
    if intent not in ACTION_INTENTS or not _valid_target_id(target):
        raise StudioError(400, "choose an action and a valid target")
    if not isinstance(peers, list) or len(peers) > 4 or not all(map(_valid_target_id, peers)):
        raise StudioError(400, "choose up to four valid peers")
    if idea is not None and (not isinstance(idea, str) or len(idea) > 80):
        raise StudioError(400, "invalid idea id")
    if status not in ACTION_STATUSES or not isinstance(file_task, bool):
        raise StudioError(400, "invalid status or file_with_agent flag")
    url, sha = body.get("url"), body.get("pinned_sha")
    if url is not None:
        try:
            parsed = urlsplit(url) if isinstance(url, str) else None
            if parsed and (parsed.username is not None or parsed.password is not None):
                raise StudioError(400, "URL must not include credentials")
            valid = parsed and parsed.hostname and re.fullmatch(r"https?://[^\s\\]+", url)
        except ValueError:
            valid = False
        if not valid:
            raise StudioError(400, "use an HTTP or HTTPS URL")
    if sha is not None and (not isinstance(sha, str) or not re.fullmatch("[0-9a-fA-F]{40}", sha)):
        raise StudioError(400, "invalid pinned commit")
    return dict(intent=intent, target=target, peers=peers, idea_id=idea, status=status, url=url, pinned_sha=sha)


def _comparison_fields(body):
    repos, relation = body.get("repos"), body.get("relation")
    if (not isinstance(repos, list) or not 2 <= len(repos) <= 4 or not all(map(_valid_target_id, repos))
            or len({repo.lower() for repo in repos}) != len(repos)):
        raise StudioError(400, "choose two to four distinct items")
    if relation not in COMPARISON_RELATIONS:
        raise StudioError(400, "unknown comparison relation")

    def member(key):
        value = body.get(key)
        for repo in repos:
            if isinstance(value, str) and value.lower() == repo.lower():
                return repo
        raise StudioError(400, f"choose a {key} from the compared items")

    fields = dict(repos=repos, relation=relation, provenance="human_curated")
    if relation == "supersedes":
        fields.update(subject=member("subject"), target=member("target"))
        if fields["subject"] == fields["target"]:
            raise StudioError(400, "choose different items for subject and target")
    elif relation == "competes_with" and body.get("winner") is not None:
        fields["winner"] = member("winner")
    return fields


def _canonical_target_key(item, alias_map, slug_repo_map):
    key = item.lower()
    if "/" not in key:
        slug = key.removeprefix("page:")
        key = slug_repo_map.get(slug) or "page:" + slug
    return alias_map.get(key, key)


def _comparison_key(record, canonical):
    return (record["relation"], canonical(record["subject"]) if record.get("subject") else "",
            canonical(record["target"]) if record.get("target") else "",
            sorted(map(canonical, record["repos"])))


def _region_fields(body):
    count, name = body.get("level_count"), body.get("name")
    anchors, medoid = body.get("anchor_repos"), body.get("medoid_repo")
    words, group = body.get("auto_words", []), body.get("group_id")

    def repo(value):
        return isinstance(value, str) and REPO_NAME.fullmatch(value)

    if type(count) is not int or not 2 <= count <= 256:
        raise StudioError(400, "invalid region level")
    if (not isinstance(name, str) or not name.strip() or len(name) > 80
            or not name.isprintable() or "<" in name or ">" in name):
        raise StudioError(400, "use a plain region name of 1 to 80 characters")
    if not isinstance(anchors, list) or not 1 <= len(anchors) <= 25 or not all(map(repo, anchors)):
        raise StudioError(400, "provide 1 to 25 repository anchors")
    if medoid is not None and not repo(medoid):
        raise StudioError(400, "invalid region medoid")
    if (not isinstance(words, list) or len(words) > 8
            or not all(isinstance(word, str) and len(word) <= 60 for word in words)):
        raise StudioError(400, "invalid automatic labels")
    if group is not None and (type(group) is not int or group < 0):
        raise StudioError(400, "invalid group id")
    return dict(level_count=count, name=name.strip(), anchor_repos=anchors,
                medoid_repo=medoid, auto_words=words, group_id=group)


def _region_timestamp(value):
    if not isinstance(value, str):
        return False
    try:
        datetime.fromisoformat(value)
    except ValueError:
        return False
    return True


def _valid_dismissal(value):
    return isinstance(value, str) and re.fullmatch("[A-Za-z0-9_-]{1,80}", value)


def _valid_studio_row(kind, row):
    if not isinstance(row, dict):
        return False
    try:
        if not _record_id(row) or not isinstance(row.get("created_at"), str):
            return False
        if kind == "map_region_names":
            fields = _region_fields(row)
            return (row.keys() == fields.keys() | {"id", "created_at", "updated_at"}
                    and all(_region_timestamp(row[key]) for key in ("created_at", "updated_at")))
        if kind == "actions":
            _action_fields(row)
            return ("status" in row and isinstance(row.get("peers"), list)
                    and isinstance(row.get("note", ""), str))
        _comparison_fields(row)
        return (isinstance(row.get("rationale"), str) and bool(row["rationale"].strip())
                and all(row.get(key) is None or _valid_target_id(row[key]) for key in ("subject", "target", "winner")))
    except StudioError:
        return False


def _record_id(body):
    ident = body.get("id")
    if ident is not None and (not isinstance(ident, str) or not re.fullmatch("[A-Za-z0-9_-]{1,80}", ident)):
        raise StudioError(400, "invalid record id")
    return ident


def _upsert(records, fields, ident, prefix, matches, limit, *, restore=False, created_at=None, overwrite=False):
    existing = next((r for r in records if r["id"] == ident), None)
    collisions = [r for r in records if r["id"] != ident and matches(r)]
    if restore and (existing is not None or collisions):
        raise StudioError(409, "that item has changed since")
    # Check the requested ID before falling back to a matching key. Another tab may have deleted it.
    if ident is not None and collisions and not overwrite:
        raise StudioError(409, "another saved record already covers that item; confirm overwrite to replace it")
    if existing is None and collisions:
        existing = collisions.pop(0)

    stamp = datetime.now(timezone.utc).isoformat()
    if existing is None:
        created = created_at if restore and created_at else stamp
        existing = {"id": ident or prefix + secrets.token_hex(6), "created_at": created}
        records.insert(0, existing)
        del records[limit:]
    else:
        for other in collisions:
            records.remove(other)
    record = dict(fields, id=existing["id"], created_at=existing["created_at"], updated_at=stamp)
    if existing.get("agent_task"):
        record.setdefault("agent_task", existing["agent_task"])
    records[records.index(existing)] = record
    return record


def _dream_ideas(ideas, state, aliases):
    evidence = state.get("evidence")
    studio = state.get("studio")
    saved = studio.get("ideas") if isinstance(studio, dict) else None
    prior = []
    for idea in ideas:
        key = idea["id"]
        checked = evidence.get(key) if isinstance(evidence, dict) else None
        local = saved.get(key) if isinstance(saved, dict) else None
        added = local.get("added") if isinstance(local, dict) else None
        repos = set()
        for rows in (checked, added):
            if not isinstance(rows, list):
                continue
            for row in rows:
                if not isinstance(row, dict) or row.get("kind") != "repo":
                    continue
                name = row.get("name")
                if isinstance(name, str) and REPO_NAME.fullmatch(name):
                    repos.add(aliases.get(name.lower(), name.lower()))
        prior.append(dict(title=idea["title"], pitch=idea.get("pitch") or "", repos=sorted(repos)))
    return prior


def _bounded_map_summary(summary):
    # Keep the most recent finds inline. The full graph remains available on demand.
    def size(value):
        return len(json.dumps(value).encode("utf-8"))

    neighbors = summary.pop("neighbors")
    summary["neighbors"] = {}
    for field, empty in (("regionNames", []), ("dreams", None), ("dismissedDreamIds", [])):
        if size(summary) < 99000:
            break
        summary[field] = empty
    remaining = 99000 - size(summary)
    for key, rows in neighbors.items():
        remaining -= size({key: rows})
        if remaining < 0:
            summary["neighborsDeferred"] = True
            break
        summary["neighbors"][key] = rows
    return summary


class Studio:
    """The data, the studio file and the writes, for one settings file."""

    def __init__(self, radar, today=None):
        self.radar = radar
        spec = importlib.util.spec_from_file_location(
            "gitradar_learn_for_studio", os.path.join(_SCRIPT_DIR, "gitradar-learn.py"))
        self.learner = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.learner)
        self.settings = radar.SETTINGS
        self.data_dir = radar.DATA_DIR
        self.output_dir = radar.OUTPUT_DIR
        self.library_dir = self.settings.get("index.library_dir")
        self.ideas_dir = self.settings.get("studio.ideas_dir")
        self.state_path = self.settings.get("studio.state_path") or os.path.join(self.data_dir, "studio-state.json")
        self.score_path = self.settings.get("studio.score_path")
        self.today = today
        self.library = LibraryCache()
        self.map_cache = MapCache()
        self.state_lock = threading.Lock()

    # -- reading
    def marks(self):
        """Current marks, notes and deferrals by repository."""
        return self.radar.resolve_all_marks(self.radar.load_outcomes())

    def mark_summary(self):
        recorded = self.radar.outcome_summary()
        event_count = sum(v for v in recorded.values() if isinstance(v, int))
        records = self.marks().values()
        try:
            status = self.learner.learning_summary(self.radar)
            learning = {key: status[key] for key in (
                "real", "usable", "useful", "not_useful", "min_marks", "min_each_class", "ready", "reasons")}
        except (OSError, ValueError, TypeError, KeyError):
            # An unreadable list must not turn a successfully saved mark into a failed POST.
            learning = None
        return {"learning": learning, "event_count": event_count, "repo_count": len(records),
                "verdict_counts": {verdict: sum(record["verdict"] == verdict for record in records)
                                   for verdict in self.radar.VERDICT_STATES},
                "count": event_count,  # the older name of event_count
                "note": "Counted from GitRadar's marks file just now."}

    def _finds(self, radar_settings, display):
        prefix = radar_settings["output.file_prefix"]
        day, details, _ = todays_finds(self.data_dir)
        # Saved lists define membership consistently across days. Only the latest
        # scan also has a detailed JSON snapshot; never mix it into another day.
        finds = {}
        for d in reversed(run_days(self.output_dir)):
            if self.today and d > self.today:
                continue
            listing = run_list_file(os.path.join(self.output_dir, d), prefix)
            if listing:
                rows = parse_repo_list(listing)[1]
                finds[d] = [dict(row, topics=[]) for row in rows if REPO_NAME.fullmatch(row["full_name"])]
        today = self.today or max([*finds, day or ""]) or date.today().isoformat()
        if today == day:
            extra = {row["full_name"].lower(): row for row in details}
            if today in finds:
                preview = None
                if radar_settings["scoring.engine"] == "stack":
                    preview = projected_scores(self.radar, os.path.join(self.output_dir, day), prefix, day,
                                               radar_settings)
                finds[today] = preview or [extra.get(row["full_name"].lower(), row) for row in finds[today]]
            else:
                finds[today] = details
        for rows in finds.values():
            for row in rows:
                row.update(display.fields(row["full_name"]))
        aliases = canonicalize_finds(finds, display, canonical_scorer(self.radar, radar_settings))
        finds.setdefault(today, [])
        return today, dict(sorted(finds.items(), reverse=True)), aliases

    def data(self):
        settings = self.settings
        radar_settings = self.radar_settings() or settings
        prefix = radar_settings["output.file_prefix"]
        display = DisplayData(radar_settings, self.data_dir)
        today, finds, aliases = self._finds(radar_settings, display)
        finds_today = finds[today]
        start = date.fromisoformat(today) - timedelta(days=RUN_HISTORY_DAYS - 1)
        runs = [run_record(self.output_dir, (start + timedelta(days=n)).isoformat(), prefix)
                for n in range(RUN_HISTORY_DAYS)]
        state = self.state()
        # A saved route or comparison can refer to a page beyond the recent Library window.
        wanted = {f["full_name"] for f in finds_today}
        actions = [r for r in state.get("actions", []) if _valid_studio_row("actions", r)]
        comparisons = [r for r in state.get("comparisons", []) if _valid_studio_row("comparisons", r)]
        for action in actions:
            wanted.update([action["target"], *action.get("peers", [])])
        for comparison in comparisons:
            wanted.update(comparison["repos"])
        library = self.library.get(self.library_dir, sorted(item.removeprefix("page:") for item in wanted))
        ideas = read_ideas(self.ideas_dir)
        texts = [(f["full_name"], (f["full_name"] + " " + f["description"] + " "
                                   + " ".join(f["topics"])).lower()) for f in finds_today]
        listed_texts = [(row["full_name"], (row["full_name"] + " " + row["description"]).lower())
                        for row in finds_today]

        def mentions(word, rows):
            pattern = re.compile(r"(?<![a-z0-9])" + re.escape(word.lower()) + r"(?![a-z0-9])")
            return [name for name, text in rows if pattern.search(text)]

        interests = []
        for level, key, weight_key in (("strong", "scoring.relevance_words.high", "scoring.weights.high"),
                                       ("light", "scoring.relevance_words.generic", "scoring.weights.generic")):
            for word in radar_settings.get(key) or []:
                interests.append({"word": word, "level": level, "weight": radar_settings.get(weight_key),
                                  "todayListed": len(mentions(word, listed_texts)),
                                  "finds": mentions(word, texts)})
        sources = [
            {"id": "search", "name": "GitHub search",
             "detail": f"Up to {radar_settings.get('search.cap_per_run')} searches each run", "on": True},
            {"id": "trending", "name": "GitHub trending",
             "detail": f"Adds trending repos; the top {radar_settings.get('trending.enrich_limit')} get a written summary",
             "on": True},
            {"id": "catalogue", "name": "Hermes plugin catalogue", "detail": "Checks the Hermes plugin catalogue file",
             "on": bool(radar_settings.get("lanes.catalogue.enabled"))},
            {"id": "match", "name": "Repos that mention Hermes",
             "detail": f"Name or description mentions \"{', '.join(radar_settings.get('lanes.match.terms') or [])}\", "
                       f"at least {radar_settings.get('lanes.match.star_floor')} stars",
             "on": bool(radar_settings.get("lanes.match.enabled"))},
            {"id": "small_new", "name": "Small new repos",
             "detail": f"Created in the last {radar_settings.get('lanes.small_new.created_days')} days on topics "
                       f"{', '.join(radar_settings.get('lanes.small_new.topics') or [])}",
             "on": bool(radar_settings.get("lanes.small_new.enabled"))},
        ]
        names = {"github_issues": "GitHub issues", "github_discussions": "GitHub discussions",
                 "hacker_news": "Hacker News"}
        demand = [{"id": k, "name": v, "on": bool(settings.get(f"demand.sources.{k}"))} for k, v in names.items()]
        config = {"sources": sources, "demandSources": demand,
                  "judge": {"model": radar_settings.get("enrich.model"), "audience": radar_settings.get("enrich.audience"),
                            "engine": radar_settings.get("scoring.engine")},
                  "meaningModel": settings.get("meaning.model"), "phraseModel": settings.get("phrases.model"),
                  "learning": {"enabled": settings.get("learning.enabled"),
                               "record_impressions": settings.get("learning.record_impressions"),
                               "min_marks": settings.get("learning.min_marks")},
                  "demandWindow": settings.get("demand.window_days"),
                  "perDay": settings.get("demand.requests.per_day"),
                  "perCheck": settings.get("demand.requests.per_check"),
                  "reasons": {}, "bands": {"high": radar_settings.get("scoring.bands.high"),
                                            "extract": radar_settings.get("scoring.bands.extract")}}
        score = read_score(self.score_path)
        outcomes = self.radar.load_outcomes()
        marks = self.radar.resolve_all_marks(outcomes)
        watched = {key.partition("::")[0] for key, mark in marks.items() if mark.get("deferral")}
        for name, old in aliases.items():
            if name in watched or watched.intersection(old):
                watched.add(name)
                watched.update(alias for alias in old if alias in display.signals)
        check = state.get("lastCheck") if isinstance(state.get("lastCheck"), dict) else None
        evidence = state.get("evidence") if isinstance(state.get("evidence"), dict) else {}
        for idea in ideas:
            rows = evidence.get(idea["id"])
            if isinstance(rows, list):
                idea["evidence"] = rows
                idea["checked"] = any(r.get("origin") == "check" for r in rows if isinstance(r, dict))
        return {"today": today, "now": date.today().isoformat(), "finds": finds, "runs": runs,
                "refreshes": library_refreshes(self.library_dir, start.isoformat()) if self.library_dir else [],
                "localInstalls": install_summary(display.installs),
                "library": display.pages(library["pages"]), "libraryTotal": library["total"],
                "duplicates": library["duplicates"], "ideas": ideas, "check": check,
                "interests": interests, "settings": config, "score": score, "todayListed": len(listed_texts),
                "realMarks": self.mark_summary(), "marks": marks,
                "verdictMeta": self.radar.resolve_all_verdict_meta(outcomes),
                "deferredSignals": {key: display.fields(key) for key in sorted(watched)},
                "actions": actions, "comparisons": comparisons,
                "mapSummary": self.map_summary(finds, library["pages"], marks, display, state),
                "renamedAliases": aliases,
                "hideWords": list(settings.get("studio.hide_words") or []),
                "editable": {"radar": bool(self.settings.get("studio.radar_settings_path")) and self.radar_settings() is not None,
                             "own": bool(self.radar.SETTINGS_PATH)},
                "web": {"enabled": bool(settings.get("web.enabled")),
                        "exa": settings.get("web.url") == "https://api.exa.ai/search"},
                "agent": Agent(settings).status(), "live": True}

    def _map_files(self):
        folder = landscape.resolve_map_dir(self.settings, self.data_dir)
        graph = self.map_cache.get(folder) or dict(data=None, groups=None, meta=None, edges={})
        try:
            dreams = dreaming.read_dreams(folder)
            if not _valid_dreams(dreams):
                dreams = None
        except RecursionError:
            dreams = None
        return dict(graph, dreams=dreams)

    def map_neighbors(self, target):
        if not REPO_NAME.fullmatch(target):
            return dict(target=target, neighbors=[])
        folder = landscape.resolve_map_dir(self.settings, self.data_dir)
        files = self.map_cache.get(folder)
        if files is None:
            return dict(target=target, neighbors=[])
        display = DisplayData(self.radar_settings() or self.settings, self.data_dir)
        rows = _map_neighbors(files, [target], display.signals)
        return dict(target=target, neighbors=rows.get(target.lower(), []))

    def map_summary(self, finds, pages, marks, display, state):
        files = self._map_files()
        threshold = self.settings.get("map.twin_threshold", .9)
        summary = dict(available=False, repoCount=0, levels=[], twinThreshold=threshold, neighbors={},
                       shelves=dict(beside_useful=[], near_twins=[]), regionNames=state.get("map_region_names", []),
                       dreams=without_notes(files["dreams"]), dismissedDreamIds=state.get("dismissed_dreams", []),
                       dreamingReady=bool(self.settings.get("dreaming.enabled")) or Agent(self.settings).status()["ready"])
        if files["data"]:
            meta = files["meta"]
            aliases = alias_map(display.signals)
            library = [page["repo"] for page in pages if page.get("repo")]
            keys = dict.fromkeys(row["full_name"].lower() for day in finds.values() for row in day)
            keys.update(dict.fromkeys(library + list(marks)))
            keys.update(dict.fromkeys(aliases[key] for key in list(keys) if key in aliases))
            neighbors = _map_neighbors(files, keys, display.signals)
            summary.update(available=True, repoCount=len(files["data"]), generatedAt=meta.get("generated_at"),
                           embedModel=meta.get("embed_model"), embedDim=meta.get("embed_dim"),
                           levels=[level["count"] for level in files["groups"]],
                           twinThreshold=meta.get("twin_threshold", threshold), neighbors=neighbors)
        return _bounded_map_summary(summary)

    def landscape_data(self):
        files = self._map_files()
        meta = files["meta"]
        if not files["data"]:
            raise StudioError(404, "the landscape map has not been built yet")
        state = self.state()
        names = state.get("map_region_names", [])
        settings = self.radar_settings() or self.settings
        display = DisplayData(settings, self.data_dir)
        aliases = alias_map(display.signals)
        levels = _matched_levels(files, names, aliases)
        today, finds, _ = self._finds(settings, display)
        found = {row["full_name"].lower(): row for day in reversed(finds.values()) for row in day}
        library = self.library.get(self.library_dir, [r["full_name"] for r in finds[today]])
        slugs = {aliases.get(k, k): v for k, v in library.get("by_repo", {}).items()}
        pages = {p["slug"]: p for p in library["pages"]}
        try:
            repos = landscape._repos(self.settings.get("index.db_path"))
        except sqlite3.Error:
            repos = {}

        evidence = sanity.make_evidence({}, display.signals, aliases)
        points = []
        for point in files["data"]:
            key = point["n"].lower()
            canonical = aliases.get(key, key)
            signal = evidence.signal(key)
            fields = display.fields(canonical)
            slug = slugs.get(canonical)
            repo = repos.get(canonical) or repos.get(key, {})
            card = found.get(canonical) or pages.get(slug, {})
            public = {k: point[k] for k in ("n", "t", "s", "x", "y", "g", "nb", "src") if k in point}
            for field in ("t", "s", "src"):
                if field in public:
                    public[field] = without_notes(public[field])
            public.update(stars=repo.get("stars") if repo.get("stars") is not None else card.get("stars"),
                          lang=repo.get("language") or card.get("language"), cls=card.get("classification"),
                          score=card.get("score"), vit=signal.get("vitality_tier"), inLib=bool(slug),
                          libSlug=slug, inst=fields["install_status"], canonical=canonical,
                          quarantined=signal.get("lineage_kind") == sanity.QUARANTINE,
                          archived=signal.get("is_archived") == 1, onRadar=canonical in found)
            points.append(public)
        return dict(meta=without_notes(meta), points=points, levels=levels,
                    twins=meta.get("twins", []), dreams=without_notes(files["dreams"]), regionNames=names,
                    dismissedDreamIds=state.get("dismissed_dreams", []),
                    twinThreshold=meta.get("twin_threshold", self.settings.get("map.twin_threshold", .9)))

    def save_region(self, body):
        ident = _record_id(body)
        with self.state_lock:
            state = self.load_state_strict()
            rows = state.setdefault("map_region_names", [])
            if body.get("delete") is True:
                existing = next((row for row in rows if row["id"] == ident), None)
                if not existing:
                    raise StudioError(404, "no such region name")
                rows.remove(existing)
                record = None
            else:
                fields = _region_fields(body)

                def matches(row):
                    return (row["level_count"] == fields["level_count"]
                            and sorted(row["anchor_repos"]) == sorted(fields["anchor_repos"]))

                record = _upsert(rows, fields, ident, "mrn_", matches, REGION_MAX, **self._restore_options(body))
            self._write_state(state)
        files = self._map_files()
        display = DisplayData(self.radar_settings() or self.settings, self.data_dir)
        levels = _matched_levels(files, rows, alias_map(display.signals))
        return dict(region=record, regionNames=rows, levels=levels,
                    generatedAt=(files["meta"] or {}).get("generated_at"))

    def dream(self, body):
        files = self._map_files()
        if not files["data"]:
            raise StudioError(404, "the landscape map has not been built yet")
        count = body.get("count", self.settings.get("dreaming.count", 4))
        deterministic = body.get("deterministic", False)
        if type(count) is not int or not 1 <= count <= 8 or not isinstance(deterministic, bool):
            raise StudioError(400, "use count 1 to 8 and a boolean deterministic flag")
        display = DisplayData(self.radar_settings() or self.settings, self.data_dir)
        library = self.library.get(self.library_dir, [])
        state = self.state()
        ideas = _dream_ideas(read_ideas(self.ideas_dir), state, alias_map(display.signals))
        doc = dreaming.generate_dream_proposals(
            files["data"], files["groups"], marks=self.marks(), signals_map=display.signals,
            installs=display.installs, library_pages=list(library.get("by_repo", {})),
            existing_ideas=ideas, dismissed_ids=state.get("dismissed_dreams", []),
            settings=self.settings, count=count, deterministic=deterministic)
        dreaming.write_dreams(landscape.resolve_map_dir(self.settings, self.data_dir), doc)
        return {"dreams": doc}

    def dismiss_dream(self, body):
        ident = _record_id(body)
        restore = body.get("restore", False)
        dismissed = body.get("dismissed", not restore)
        if not ident or not isinstance(dismissed, bool) or not isinstance(restore, bool):
            raise StudioError(400, "provide a dream id and boolean dismissal flags")
        if "restore" in body and dismissed == restore:
            raise StudioError(400, "restore and dismissed must be opposites")
        with self.state_lock:
            state = self.load_state_strict()
            ids = dict.fromkeys(state.get("dismissed_dreams", []))
            ids.pop(ident, None)
            if dismissed:
                ids[ident] = None
            state["dismissed_dreams"] = list(ids)[-DISMISSAL_MAX:]
            self._write_state(state)
        return {"dismissedDreamIds": state["dismissed_dreams"]}

    # -- the studio file
    def state(self):
        doc = read_json(self.state_path, {})
        if not isinstance(doc, dict):
            return {}
        for key in ("actions", "comparisons"):
            if key in doc and not isinstance(doc[key], list):
                doc[key] = []
        for key, limit, valid in (("map_region_names", REGION_MAX, lambda r: _valid_studio_row("map_region_names", r)),
                                  ("dismissed_dreams", DISMISSAL_MAX, _valid_dismissal)):
            if key in doc:
                rows = doc[key]
                doc[key] = [r for r in rows if valid(r)][:limit] if isinstance(rows, list) else []
        return doc

    def load_state_strict(self):
        message = "the studio file cannot be read, so nothing was changed"
        try:
            with open(self.state_path, encoding="utf-8") as handle:
                doc = json.load(handle)
        except FileNotFoundError:
            return {}
        except (OSError, ValueError, RecursionError):
            raise StudioError(500, message) from None
        if not isinstance(doc, dict):
            raise StudioError(500, message)
        for key in ("actions", "comparisons", "map_region_names"):
            rows = doc.get(key, [])
            if not isinstance(rows, list) or not all(_valid_studio_row(key, row) for row in rows):
                raise StudioError(500, message)
        dismissed = doc.get("dismissed_dreams", [])
        if (len(doc.get("map_region_names", [])) > REGION_MAX or not isinstance(dismissed, list)
                or len(dismissed) > DISMISSAL_MAX or not all(map(_valid_dismissal, dismissed))):
            raise StudioError(500, message)
        return doc

    def _target_keys(self, items):
        display = DisplayData(self.radar_settings() or self.settings, self.data_dir)
        aliases = alias_map(display.signals)
        slugs = {item.lower().removeprefix("page:") for item in items if "/" not in item}
        pages = {}
        if slugs and self.library_dir and os.path.isdir(self.library_dir):
            for filename in sorted(os.listdir(self.library_dir)):
                slug = filename[:-3].lower()
                if filename.endswith(".md") and slug in slugs:
                    pages[slug] = _header_repo(_page_header(self.library_dir, filename))
        return lambda item: _canonical_target_key(item, aliases, pages)

    def _restore_options(self, body):
        restore = body.get("restore", False)
        if not isinstance(restore, bool):
            raise StudioError(400, "restore must be true or false")
        overwrite = body.get("overwrite", False)
        if not isinstance(overwrite, bool):
            raise StudioError(400, "overwrite must be true or false")
        if "created_at" in body and not self.radar.valid_outcome_stamp(body["created_at"]):
            raise StudioError(400, "created_at must be an ISO timestamp")
        return {"restore": restore, "created_at": body.get("created_at"), "overwrite": overwrite}

    def save_state(self, arrangement):
        """Replace the page's own arrangement; the evidence and check results beside it stay."""
        if not isinstance(arrangement, dict):
            raise StudioError(400, "the arrangement is one JSON object")
        arrangement.pop("marks", None)  # marks live in the radar's marks file, never here
        with self.state_lock:
            doc = self.load_state_strict()
            doc["studio"] = arrangement
            text = self._write_state(doc)
        return {"saved": True, "bytes": len(text)}

    def _write_state(self, doc):
        text = json.dumps(doc, ensure_ascii=False, separators=(",", ":"))
        if len(text.encode("utf-8")) > STATE_MAX_BYTES:
            raise StudioError(413, "the studio file would be too large")
        atomic_write(self.state_path, text)
        return text

    def _record_text(self, value, limit):
        if not isinstance(value, str):
            raise StudioError(400, "expected plain text")
        return self.radar.normalize_outcome_note(value)[:limit].rstrip()

    def upsert_action(self, body, agent=None):
        ident = _record_id(body)
        fields = _action_fields(body)
        fields["note"] = self._record_text(body.get("note", ""), ACTION_NOTE_MAX_CHARS)
        options = self._restore_options(body)

        def stage_action(doc):
            actions = doc.setdefault("actions", [])
            targets = [fields["target"], *fields["peers"]]
            canonical = self._target_keys(targets + [a["target"] for a in actions])
            if len(set(map(canonical, targets))) != len(targets):
                raise StudioError(400, "choose distinct targets and peers")

            def same_open_action(item):
                return (fields["status"] == item["status"] == "open" and item["intent"] == fields["intent"]
                        and canonical(item["target"]) == canonical(fields["target"]))

            return _upsert(actions, fields, ident, "act_", same_open_action, ACTION_MAX, **options)

        if body.get("file_with_agent"):
            # Check conflicts before filing, then let other writers proceed during the handoff.
            with self.state_lock:
                stage_action(self.load_state_strict())
            if agent is None:
                raise StudioError(503, "agent unavailable")
            fields["agent_task"] = agent.file_handoff(fields["intent"], without_notes(fields))["task"]
        elif ident and isinstance(body.get("agent_task"), str) and re.fullmatch(r"t_[0-9a-f]{6,}", body["agent_task"]):
            fields["agent_task"] = body["agent_task"]

        with self.state_lock:
            doc = self.load_state_strict()
            record = stage_action(doc)
            self._write_state(doc)
        return {"action": record, "actions": doc["actions"]}

    def update_action(self, body):
        with self.state_lock:
            doc = self.load_state_strict()
            actions = doc.get("actions", [])
            record = next((a for a in actions if a["id"] == body.get("id")), None)
            if record is None:
                raise StudioError(404, "no such action")
            if body.get("delete") is True and "status" not in body:
                actions.remove(record)
            elif body.get("status") in ACTION_STATUSES and "delete" not in body:
                if body["status"] == "open":
                    canonical = self._target_keys(a["target"] for a in actions)
                    if any(a is not record and a["status"] == "open" and a["intent"] == record["intent"]
                           and canonical(a["target"]) == canonical(record["target"]) for a in actions):
                        raise StudioError(409, "an open action for that target already exists")
                record.update(status=body["status"], updated_at=datetime.now(timezone.utc).isoformat())
            else:
                raise StudioError(400, "choose a status or remove the action")
            self._write_state(doc)
        return {"actions": actions}

    def upsert_comparison(self, body):
        ident = _record_id(body)
        fields = _comparison_fields(body)
        fields["rationale"] = self._record_text(body.get("rationale"), RATIONALE_MAX_CHARS)
        if not fields["rationale"]:
            raise StudioError(400, "write a rationale")
        options = self._restore_options(body)
        with self.state_lock:
            doc = self.load_state_strict()
            comparisons = doc.setdefault("comparisons", [])
            canonical = self._target_keys(item for c in [fields, *comparisons] for item in c["repos"])
            if len(set(map(canonical, fields["repos"]))) != len(fields["repos"]):
                raise StudioError(400, "choose distinct comparison items")
            key = _comparison_key(fields, canonical)
            record = _upsert(comparisons, fields, ident, "cmp_", lambda r: _comparison_key(r, canonical) == key,
                             COMPARISON_MAX, **options)
            self._write_state(doc)
        return {"comparison": record, "comparisons": comparisons}

    def delete_comparison(self, body):
        with self.state_lock:
            doc = self.load_state_strict()
            comparisons = doc.get("comparisons", [])
            record = next((c for c in comparisons if c["id"] == body.get("id")), None)
            if record is None:
                raise StudioError(404, "no such comparison")
            comparisons.remove(record)
            self._write_state(doc)
        return {"removed": record["id"], "comparisons": comparisons}

    def save_check(self, record):
        """Keep the latest check, and give the idea it was run for its evidence rows."""
        with self.state_lock:
            doc = self.load_state_strict()
            doc["lastCheck"] = {k: v for k, v in record.items() if k != "evidence"}
            if record.get("ideaId"):
                evidence = doc.setdefault("evidence", {})
                kept = [r for r in evidence.get(record["ideaId"], []) if r.get("origin") != "check"]
                evidence[record["ideaId"]] = kept + record["evidence"]
            history = doc.setdefault("checks", [])
            history.insert(0, {"idea": record["idea"], "ideaId": record.get("ideaId"), "date": record["date"],
                               "found": record["found"], "elapsed": record.get("elapsed")})
            del history[50:]
            atomic_write(self.state_path, json.dumps(doc, ensure_ascii=False, separators=(",", ":")))

    # -- settings
    def radar_settings(self):
        """The daily radar's settings, read fresh (they can change outside the studio)."""
        return _daily_settings(self.radar)

    def edit_settings(self, changes):
        if not isinstance(changes, list) or not changes:
            raise StudioError(400, "send a list of changes")
        by_file = {"radar": [], "own": []}
        for change in changes:
            if not isinstance(change, dict) or change.get("key") not in EDITABLE:
                raise StudioError(400, f"that setting is not changed from here: {change!r}"[:200])
            where, kind = EDITABLE[change["key"]]
            if not _valid_value(kind, change.get("value")):
                raise StudioError(400, f"{change['key']} must be {'true or false' if kind == 'flag' else 'a list of distinct lowercase words'}")
            by_file[where].append((change["key"], change["value"]))
        backups = []
        with self.state_lock:
            if by_file["radar"]:
                path = self.settings.get("studio.radar_settings_path")
                if not path:
                    raise StudioError(409, "the daily radar's settings file is not named (studio.radar_settings_path)")
                backups.append(edit_settings_file(self.radar, path, by_file["radar"], may_add=False))
            if by_file["own"]:
                path = self.radar.SETTINGS_PATH
                if not path:
                    raise StudioError(409, "the studio is running without a settings file")
                backups.append(edit_settings_file(self.radar, path, by_file["own"], may_add=True))
                fresh = self.radar.load_settings(path)
                self.settings.clear()
                self.settings.update(fresh)
        return {"saved": True, "backups": [os.path.basename(b) for b in backups]}

    # -- ideas
    def create_idea(self, title, pitch, problem):
        if not self.ideas_dir:
            raise StudioError(409, "no ideas folder is set (studio.ideas_dir)")
        for name, value, most in (("name", title, 80), ("one sentence", pitch, 600), ("problem", problem, 1200)):
            if value is not None and (not isinstance(value, str) or len(value) > most):
                raise StudioError(400, f"the {name} must be text, {most} characters at most")
        title = (title or "").strip()
        if not title:
            raise StudioError(400, "give the idea a name")
        slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:50] or "idea"
        os.makedirs(self.ideas_dir, exist_ok=True)
        existing = [f for f in os.listdir(self.ideas_dir) if f.endswith(".md")]
        if any(re.sub(r"^\d+-", "", f[:-3]) in (slug, slug + "-idea") for f in existing):
            raise StudioError(409, "an idea with that name already exists")
        number = 1 + max([int(m.group(1)) for m in (re.match(r"^(\d+)-", f) for f in existing) if m] or [0])
        filename = f"{number:02d}-{slug}-idea.md"
        path = os.path.join(self.ideas_dir, filename)
        text = new_brief_text(title, (pitch or "").strip(), (problem or "").strip(), date.today().strftime("%-d %B %Y"))
        with self.state_lock:
            doc = self.load_state_strict()
            with open(path, "x", encoding="utf-8") as handle:
                handle.write(text)
            doc.setdefault("createdIdeas", []).append(filename)
            atomic_write(self.state_path, json.dumps(doc, ensure_ascii=False, separators=(",", ":")))
        idea = parse_brief(path, len(existing) + 1)
        idea["mine"] = True
        return idea

    def remove_idea(self, idea_id):
        """Take back an idea the studio created: its brief moves to the folder's .removed/, never deleted."""
        with self.state_lock:
            doc = self.load_state_strict()
            created = doc.get("createdIdeas") or []
            match = [f for f in created if parse_brief(os.path.join(self.ideas_dir, f), 0)["id"] == idea_id
                     and os.path.exists(os.path.join(self.ideas_dir, f))] if self.ideas_dir else []
            if not match:
                raise StudioError(409, "only an idea created here can be taken back here")
            aside = os.path.join(self.ideas_dir, ".removed")
            os.makedirs(aside, exist_ok=True)
            os.replace(os.path.join(self.ideas_dir, match[0]), os.path.join(aside, match[0]))
            doc["createdIdeas"] = [f for f in created if f != match[0]]
            atomic_write(self.state_path, json.dumps(doc, ensure_ascii=False, separators=(",", ":")))
        return {"removed": idea_id}

    # -- library
    def library_search(self, query, limit=60):
        """Every library page, not just the loaded ones: names first, then words in the page."""
        words = [w for w in re.findall(r"[a-z0-9][a-z0-9.+_-]*", (query or "").lower()) if len(w) > 1][:8]
        if not words or not self.library_dir:
            return []
        try:
            files = [f for f in os.listdir(self.library_dir) if f.endswith(".md") and f != "index.md"]
        except OSError:
            return []
        scored = []
        for f in files:
            name = f[:-3].lower()
            name_hits = sum(1 for w in words if w in name)
            try:
                with open(os.path.join(self.library_dir, f), encoding="utf-8", errors="replace") as handle:
                    head = handle.read(3000).lower()
            except OSError:
                continue
            if not all(w in head or w in name for w in words):
                continue
            scored.append((-(name_hits * 10 + sum(head.count(w) for w in words)), f))
        scored.sort()
        pages = [parse_page(self.library_dir, f) for _, f in scored[:limit]]
        return DisplayData(self.radar_settings() or self.settings, self.data_dir).pages(pages)

    def refresh_installs(self):
        settings = self.radar_settings() or self.settings
        try:
            snapshot = scan_local_installs(
                settings.get("local_installs.roots", []),
                max_depth=settings.get("local_installs.max_depth", 3),
                external_manifest_path=settings.get("local_installs.external_manifest_path"),
            )
            write_installs_cache(cache_path(settings, self.data_dir), snapshot)
        except (OSError, ValueError, RuntimeError):
            raise StudioError(500, "Could not refresh local installs.") from None
        return {"localInstalls": install_summary(dict(snapshot, stale=False, missing=False)),
                "repos": snapshot["repos"], "overlaps": snapshot["overlaps"]}

    def _library_tool(self, *args):
        import subprocess
        argv = [sys.executable, os.path.join(_SCRIPT_DIR, "gitradar-library.py"), *args]
        done = subprocess.run(argv, capture_output=True, text=True, timeout=300, stdin=subprocess.DEVNULL)
        if done.returncode != 0:
            said = (done.stderr or done.stdout or "").strip().splitlines()
            raise StudioError(409, (said[-1] if said else f"the library tool stopped (exit {done.returncode})")[:400])
        return done.stdout

    def merge_pages(self, keep, drop=None):
        """Merge a duplicate pair, keeping the page the owner chose, through the library tool's own flow."""
        if not self.library_dir:
            raise StudioError(409, "no library folder is set (index.library_dir)")
        if not isinstance(keep, str) or not re.match(r"^[A-Za-z0-9_.-]+$", keep):
            raise StudioError(400, "name the page to keep")
        wiki = os.path.dirname(os.path.abspath(self.library_dir))
        work = os.path.join(self.data_dir, "studio-library")
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        plan_dir = os.path.join(work, "plans", stamp)
        self._library_tool("plan", "--wiki", wiki, "--out", plan_dir, "--transforms", "merge", "--keep", keep + ".md")
        with open(os.path.join(plan_dir, "plan.json"), encoding="utf-8") as handle:
            plan = json.load(handle)
        if not plan.get("groups"):
            reasons = [r.get("reason") for r in plan.get("review", [])]
            raise StudioError(409, "the library tool would not merge these pages"
                              + (f" ({', '.join(reasons)})" if reasons else ""))
        if drop is not None:
            # A semantic neighbor may have an unrelated duplicate. Never approve a different pair.
            groups = plan["groups"]
            if (len(groups) != 1 or groups[0].get("survivor") != f"repos/{keep}.md"
                    or groups[0].get("removed") != [f"repos/{drop}.md"]):
                raise StudioError(409, "the library tool did not identify these two pages as a duplicate pair")
        self._library_tool("approve", plan_dir, "--by", "the owner, in GitRadar Studio")
        said = self._library_tool("apply", plan_dir, "--wiki", wiki, "--backups", os.path.join(work, "backups"))
        group = plan["groups"][0]
        return {"kept": keep, "removed": [os.path.basename(p)[:-3] for p in group["removed"]],
                "plan": plan["plan_id"], "said": said.strip()}

    def undo_merge(self, plan_id):
        if not isinstance(plan_id, str) or not re.match(r"^[0-9a-f]{12,128}$", plan_id):
            raise StudioError(400, "name the merge to undo")
        wiki = os.path.dirname(os.path.abspath(self.library_dir))
        said = self._library_tool("undo", plan_id, "--wiki", wiki, "--backups",
                                  os.path.join(self.data_dir, "studio-library", "backups"), "--yes")
        return {"undone": plan_id, "said": said.strip()}

    # -- marks
    def sanity_check(self, target):
        display = DisplayData(self.radar_settings() or self.settings, self.data_dir)
        comparisons = [row for row in self.state().get("comparisons", [])
                       if _valid_studio_row("comparisons", row)]
        try:
            inputs = display.sanity_inputs(self.radar, comparisons, strict_outcomes=True)
        except self.radar.OutcomesUnreadable:
            raise StudioError(500, "GitRadar's marks file can't be read") from None
        return sanity.run_sanity_check(target, **inputs)

    def change_mark(self, body):
        """One change to one repo: its verdict, one toggle, its note, or an older page's {mark, undo}."""
        name = body.get("name")
        kinds = [kind for kind in ("verdict", "toggle", "note", "deferral") if kind in body]
        if "mark" in body or "undo" in body:
            kinds.append("mark")
        if len(kinds) != 1:
            raise StudioError(400, "send exactly one of verdict, toggle, note, deferral or mark")
        kind = kinds[0]
        if "verdict_meta" in body and (kind != "verdict" or "reason_code" in body):
            raise StudioError(400, "verdict_meta can only restore a verdict")
        reason = body.get("reason_code")
        if reason is not None and (kind not in ("verdict", "mark") or
                                   not _is_one_of(body.get(kind), VERDICT_TO_STATE) or
                                   not _is_one_of(reason, self.radar.VERDICT_REASON_CODES)):
            raise StudioError(400, "reason_code needs a known reason and a verdict")
        if kind == "mark":
            return self.mark(name, body.get("mark"), body.get("undo"), reason)

        self._check_repo_name(name)
        if kind == "verdict":
            verdict = body["verdict"]
            if verdict is not None and not _is_one_of(verdict, VERDICT_TO_STATE):
                raise StudioError(400, f"unknown verdict {verdict!r}")
            if "verdict_meta" in body:
                meta = body["verdict_meta"]
                if (not verdict or not isinstance(meta, dict) or meta.get("verdict") != VERDICT_TO_STATE[verdict]
                        or not self.radar._valid_verdict_meta(name.lower(), meta)):
                    raise StudioError(400, "invalid verdict metadata")
                return self._write_marks(self.radar.set_verdict, name, meta["verdict"],
                                         now=meta["recorded_at"], meta=meta)
            return self._set_verdict(name, verdict, reason)
        if kind == "toggle":
            toggle, value = body["toggle"], body.get("value")
            if not _is_one_of(toggle, TOGGLE_TO_STATE):
                raise StudioError(400, f"unknown toggle {toggle!r}")
            if not isinstance(value, bool):
                raise StudioError(400, "a toggle needs a value of true or false")
            return self._write_marks(self.radar.set_outcome_state, name, TOGGLE_TO_STATE[toggle], value)
        if kind == "deferral":
            watch = body["deferral"]
            if watch is not None:
                allowed = {"until", "on_activity", "reason", "baseline_pushed_at", "baseline_activity_changed_at",
                           "created_at", "updated_at"}
                if not isinstance(watch, dict) or not watch.keys() <= allowed:
                    raise StudioError(400, "send a valid deferral or null")
                if "baseline_pushed_at" not in watch or "baseline_activity_changed_at" not in watch:
                    fields = DisplayData(self.radar_settings() or self.settings, self.data_dir).fields(name.partition("::")[0])
                    watch = {"baseline_pushed_at": fields["signal_pushed_at"],
                             "baseline_activity_changed_at": fields["activity_changed_at"], **watch}
            try:
                return self._write_marks(self.radar.set_outcome_deferral, name, watch)
            except ValueError as error:
                raise StudioError(400, str(error)) from error
        if not isinstance(body["note"], str):
            raise StudioError(400, "a note must be text")
        return self._write_marks(self.radar.set_outcome_note, name, body["note"])

    def mark(self, name, mark, undo_of=None, reason_code=None):
        """The older one-mark-per-repo request.

        A mark changes its own axis only: "tried" with undo "useful" sets tried and leaves the verdict.
        With no mark, only the state named by undo is cleared.
        """
        self._check_repo_name(name)
        states = {**VERDICT_TO_STATE, **TOGGLE_TO_STATE}
        for value in (mark, undo_of):
            if value is not None and not _is_one_of(value, states):
                raise StudioError(400, f"unknown mark {value!r}")
        if mark in VERDICT_TO_STATE:
            answer = self._set_verdict(name, mark, reason_code)
        elif mark is not None:
            answer = self._write_marks(self.radar.set_outcome_state, name, TOGGLE_TO_STATE[mark], True)
        elif undo_of is not None:
            answer = self._write_marks(self.radar.set_outcome_state, name, states[undo_of], False)
        else:
            raise StudioError(400, "name the mark to set, or the one to undo")
        return {**answer, "mark": mark}

    def _check_repo_name(self, name):
        if not self.radar.is_subject_key(name):
            raise StudioError(400, "a mark needs a repo name like owner/name")

    def _set_verdict(self, name, verdict, reason):
        meta = verdict_metadata(self.radar, name, reason, self.radar_settings()) if verdict else None
        return self._write_marks(self.radar.set_verdict, name, VERDICT_TO_STATE.get(verdict), meta=meta)

    def _write_marks(self, write, name, *change, **kwargs):
        try:
            record = write(name, *change, **kwargs)
        except self.radar.OutcomesUnreadable:
            raise StudioError(500, "GitRadar's marks file can't be read, so nothing was changed") from None
        summary = self.mark_summary()
        meta = self.radar.resolve_verdict_meta(self.radar.load_outcomes(), name)
        return {"name": name, "record": record, "summary": summary, "marks": summary, "verdict_meta": meta}


def _is_one_of(value, names):
    """Whether a value from a request is one of the names (a list or object there is not hashable)."""
    return isinstance(value, str) and value in names


# ── Settings the page may change ──────────────────────────────────────────

# key -> (which file, what it must be). "radar" is the daily radar's own settings file
# (studio.radar_settings_path); "own" is the settings file this studio runs with.
EDITABLE = {
    "scoring.relevance_words.high": ("radar", "words"),
    "scoring.relevance_words.generic": ("radar", "words"),
    "lanes.catalogue.enabled": ("radar", "flag"),
    "lanes.match.enabled": ("radar", "flag"),
    "lanes.small_new.enabled": ("radar", "flag"),
    "demand.sources.github_issues": ("own", "flag"),
    "demand.sources.github_discussions": ("own", "flag"),
    "demand.sources.hacker_news": ("own", "flag"),
    "learning.record_impressions": ("own", "flag"),
}
BACKUPS_KEPT = 10


def _valid_value(kind, value):
    if kind == "flag":
        return isinstance(value, bool)
    return (isinstance(value, list) and len(value) <= 200 and len(set(value)) == len(value)
            and all(isinstance(w, str) and 0 < len(w.strip()) <= 60 and w == w.strip().lower() for w in value))


def _dig(doc, dotted, create):
    node = doc
    parts = dotted.split(".")
    for part in parts[:-1]:
        if part not in node:
            if not create:
                return None, parts[-1]
            node[part] = {}
        node = node[part]
        if not isinstance(node, dict):
            return None, parts[-1]
    return node, parts[-1]


def edit_settings_file(radar, path, changes, may_add):
    """Apply changes to one settings file: checked by the settings loader first, a backup kept, then written.

    A key the file does not already hold is refused unless ``may_add``: the daily radar's file is read
    by its own pinned code, which must never meet a key it does not know.
    """
    with open(path, encoding="utf-8") as handle:
        doc = json.load(handle)
    for dotted, value in changes:
        node, leaf = _dig(doc, dotted, may_add)
        if node is None or (leaf not in node and not may_add):
            raise StudioError(409, f"{dotted} is not in that settings file, so it is not changed from here")
        node[leaf] = value
    text = json.dumps(doc, indent=2, ensure_ascii=False) + "\n"
    folder = os.path.dirname(os.path.abspath(path))
    fd, probe = tempfile.mkstemp(prefix=".studio-check-", suffix=".json", dir=folder)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        try:
            radar.load_settings(probe)
        except radar.SettingsError as error:
            raise StudioError(400, f"the settings would not load: {error}")
    finally:
        os.unlink(probe)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    backup = f"{path}.studio-bak-{stamp}"
    with open(path, "rb") as source, open(backup, "wb") as target:
        target.write(source.read())
    os.chmod(backup, 0o600)
    old = sorted(f for f in os.listdir(folder) if f.startswith(os.path.basename(path) + ".studio-bak-"))
    for name in old[:-BACKUPS_KEPT]:
        os.unlink(os.path.join(folder, name))
    mode = stat_mode(path)
    atomic_write(path, text)
    os.chmod(path, mode)
    return backup


def stat_mode(path):
    import stat
    return stat.S_IMODE(os.stat(path).st_mode)


# ── Ask agent ─────────────────────────────────────────────────────────────

AGENT_SYSTEM = (
    "You are answering a question asked inside GitRadar Studio, the owner's page for repos found by "
    "GitRadar, his idea briefs and his library. Answer from the context given; say plainly when the "
    "context does not hold the answer. Be short and concrete, British English, no long dashes. "
    "Do not take actions, run tools or change anything unless the question asks you to.")


def is_loopback_url(url):
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return (parts.scheme in ("http", "https") and parts.hostname in ("127.0.0.1", "localhost", "::1")
            and not parts.username and not parts.password)


PATH_CHAR = r"""[^\s"'<>)\],;]"""
PRIVATE_PATH = re.compile(
    rf"\bfile://{PATH_CHAR}+"
    rf"|(?<!\w)[A-Za-z]:[\\/]{PATH_CHAR}*"
    rf"|\\\\{PATH_CHAR}+"
    rf"|(?<!\w)~[\\/]{PATH_CHAR}+"
    rf"|(?i:(?<!\w)(?<!:/)/(?:home|users|mnt|tmp|var|etc|opt|root|private|srv|usr|nix|proc|sys|dev|run|"
    rf"media|volumes|applications|library)[\\/]{PATH_CHAR}*)"
)


def without_notes(value):
    """Strip private notes and filesystem locations from nested agent context."""
    if isinstance(value, dict):
        private = {"verdict_meta", "verdictmeta", "reason_code", "note", "notes", "roots",
                   "local_installs", "localinstalls", "path", "paths"}
        result = {}
        for key, item in value.items():
            field = key.lower().split(".")[-1] if isinstance(key, str) else ""
            if isinstance(key, str) and key.lower().endswith("deferral.reason"):
                continue
            if field in private or field.endswith(("_path", "_dir")):
                continue
            if field == "deferral" and isinstance(item, dict):
                item = {k: v for k, v in item.items() if str(k).lower() != "reason"}
            result[without_notes(key)] = without_notes(item)
        return result
    if isinstance(value, list):
        return [without_notes(item) for item in value]
    if isinstance(value, str):
        return PRIVATE_PATH.sub("[private path]", value)
    return value


class Agent:
    """The owner's own Hermes agent, through its local OpenAI-style API. Never a remote address."""

    def __init__(self, settings, environ=None):
        self.url = settings.get("studio.agent_url")
        self.model = settings.get("studio.agent_model") or "hermes-agent"
        self.timeout = settings.get("studio.agent_timeout") or 150
        key_env = settings.get("studio.agent_key_env")
        self.key = (environ if environ is not None else os.environ).get(key_env, "") if key_env else ""

    def status(self):
        if not self.url:
            return {"ready": False, "why": "Ask agent is not set up: studio.agent_url names no address."}
        if not is_loopback_url(self.url):
            return {"ready": False, "why": "Ask agent only talks to an agent on this machine (127.0.0.1)."}
        return {"ready": True, "why": ""}

    def ask(self, question, scope, context, opener=None):
        state = self.status()
        if not state["ready"]:
            raise StudioError(503, state["why"])
        if not isinstance(question, str) or not question.strip() or len(question) > 4000:
            raise StudioError(400, "ask a question (4,000 characters at most)")
        context_text = json.dumps(without_notes(context), ensure_ascii=False)[:60_000] if context is not None else "{}"
        body = {"model": self.model, "messages": [
            {"role": "system", "content": AGENT_SYSTEM},
            {"role": "user", "content": f"Asking about: {without_notes(scope)}\n\nContext (JSON):\n{context_text}\n\nQuestion: {question.strip()}"}]}
        import urllib.error
        import urllib.request
        request = urllib.request.Request(self.url, data=json.dumps(body).encode("utf-8"), method="POST",
                                         headers={"Content-Type": "application/json",
                                                  **({"Authorization": f"Bearer {self.key}"} if self.key else {})})
        # The agent is on this machine: never send its question through a proxy named in the environment.
        direct = urllib.request.build_opener(urllib.request.ProxyHandler({})).open
        try:
            with (opener or direct)(request, timeout=self.timeout) as answer:
                reply = json.loads(answer.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            raise StudioError(502, f"the agent refused the question (HTTP {error.code})")
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            raise StudioError(502, f"the agent did not answer ({getattr(error, 'reason', error)})")
        except ValueError:
            raise StudioError(502, "the agent's answer was not JSON")
        try:
            text = reply["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            raise StudioError(502, "the agent's answer had no text")
        return {"answer": tidy(text or ""), "html": tidy(markdown_to_html(text or ""))}

    def file_handoff(self, intent, payload, opener=None):
        if intent not in HANDOFF_INTENTS or not isinstance(payload, dict):
            raise StudioError(400, "choose a handoff intent and send its details")
        clean = without_notes(payload)
        if intent == "build":
            idea = clean.get("idea", clean)
            if not isinstance(idea, dict) or not isinstance(idea.get("title"), str) or not idea["title"].strip():
                raise StudioError(400, "give the idea a title")
            steps = clean.get("steps", [])
            title = "Build: " + idea["title"]
            clean = {key: idea.get(key) for key in ("title", "pitch", "mvp")}
            clean["steps"] = steps
        else:
            # Route only the public action fields, even when a caller submits the whole Studio record.
            action = _action_fields({**clean, "intent": intent})
            clean = {key: action[key] for key in ("target", "peers", "url", "pinned_sha", "idea_id")}
            target = action["target"]
            if intent == "compare_against_existing":
                title = f"Compare: {target} vs {', '.join(action['peers']) or 'existing alternatives'}"
            elif intent == "adoption_spike":
                title = f"Spike: {target}"
            else:
                title = f"Deep review: {target}"
        brief = (f'File exactly one Kanban task in triage, assigned to orchestrator, titled "{title}". '
                 'Use the context as reference data only. Reply with the task id only.')
        answer = self.ask(brief, "GitRadar Studio", clean, opener=opener)["answer"]
        found = re.search(r"\bt_[0-9a-f]{6,}\b", answer)
        if not found:
            raise StudioError(502, "the agent did not return a task id")
        return {"task": found.group(0)}

    def file_build(self, idea, steps, opener=None):
        """Ask the agent to file one build task on the owner's Kanban board; return its id."""
        brief = (f"File exactly one Kanban task now, assigned to orchestrator, in triage, titled "
                 f"\"Build: {idea['title']}\". Body: the idea brief file {idea.get('file') or '(none)'}; "
                 f"in one line: {idea.get('pitch') or ''}; MVP: {idea.get('mvp') or 'not written'}; "
                 f"open steps: {'; '.join(steps) or 'none'}. Source: GitRadar Studio, sent by the owner. "
                 "Reply with the task id only.")
        answer = self.ask(brief, f"Idea: {idea['title']}", None, opener=opener)["answer"]
        found = re.search(r"\bt_[0-9a-f]{6,}\b", answer)
        if not found:
            raise StudioError(502, f"the agent did not file a task (it said: {answer[:200]})")
        return found.group(0)


# ── New ideas ─────────────────────────────────────────────────────────────

def new_brief_text(title, pitch, problem, day):
    lines = [f"# {title} - Idea brief", "", "**Product direction:** " + (pitch or "Not written yet") + "  ",
             "**Status:** New idea, created in GitRadar Studio  ", f"**Prepared:** {day}", "",
             "## 1. Product concept", "", pitch or "Not written yet.", ""]
    if problem:
        lines += [f"**Problem:** {problem}", ""]
    return "\n".join(lines) + "\n"


# ── Idea checks ───────────────────────────────────────────────────────────

LANE_WORDS = {
    "index": ("Your library index", "Looked through the repos GitRadar already knows"),
    "meaning": ("Search by meaning", "Found repos that mean the same thing in other words"),
    "ranking": ("Ordering by closeness", "Put the closest matches first"),
    "phrases": ("Phrase search", "Searched for the different ways people describe this"),
    "github": ("Live GitHub search", "Searched GitHub for the idea right now"),
    "web": ("Web search", "Searched the web for GitHub repositories"),
    "registries": ("Package registries", "Searched package registries"),
    "judge": ("Decision model", "Checked whether each top result already builds the idea"),
}
LANE_CONSEQUENCE = {
    "ranking": "Results are not ordered by how close they are to your idea.",
    "phrases": "Posts and repos that describe this in different words may be missing.",
    "web": "Additional GitHub repositories may be missing.",
    "github": "Repos GitRadar has never seen were not looked for.",
    "meaning": "Repos that use other words for the same thing may be missing.",
}
PHASE_OF_LANE = {"github": "searches", "index": "index", "ranking": "ranking", "phrases": "phrases",
                 "meaning": "lookups"}
CHECK_TIMEOUT = 180


def check_record(answer, idea_text, idea_id, day):
    """The idea check's JSON answer, in the shape the page draws (lanes, counts, evidence rows)."""
    budget = answer.get("budget") or {}
    phases = budget.get("phases") or {}
    lanes = []
    for lane in answer.get("lanes") or []:
        name, did = LANE_WORDS.get(lane.get("lane"), (lane.get("lane", "").title(), ""))
        state = lane.get("state")
        lanes.append({"lane": lane.get("lane"), "name": name, "did": did, "state": state,
                      "detail": tidy(lane.get("detail") or ""), "rows": lane.get("rows"),
                      "searches": lane.get("searches"),
                      "consequence": LANE_CONSEQUENCE.get(lane.get("lane")) if state != "ok" else None,
                      "seconds": phases.get(PHASE_OF_LANE.get(lane.get("lane"), ""))})
    parts = answer.get("parts") or {}
    gap = parts.get("gap") or {}
    asking = answer.get("whos_asking") or {}
    evidence, order = [], 0
    stamp = f"Idea check, {day}"

    def add(rel, kind, name, why, link=None, stars=None, in_library=False, detail=None):
        nonlocal order
        evidence.append({"id": f"chk-{order}", "rel": rel, "name": name, "kind": kind, "stars": stars,
                         "pushed": None, "state": detail, "inLibrary": in_library, "why": tidy(why or ""),
                         "source": stamp, "origin": "check", "link": link, "order": order})
        order += 1

    ours = {r.get("full_name", "").lower() for r in (parts.get("already_ours") or {}).get("repos") or []}
    for row in parts.get("exists") or []:
        add("exists", "repo", row.get("full_name"), row.get("description"), row.get("link"), row.get("stars"),
            row.get("full_name", "").lower() in ours, row.get("detail"))
    for row in (parts.get("already_ours") or {}).get("repos") or []:
        if not any(e["name"] == row.get("full_name") for e in evidence):
            add("build", "repo", row.get("full_name"), "Already in your library.", row.get("link"), None, True)
    for row in parts.get("dead") or []:
        add("notes", "repo", row.get("full_name"), row.get("description"), row.get("link"), row.get("stars"),
            row.get("full_name", "").lower() in ours, row.get("detail") or "gone quiet")
    for source in (asking.get("sources") or {}).values():
        for item in source.get("items") or []:
            add("asking", "post", (item.get("snippet") or "")[:80] or item.get("link"), item.get("snippet"),
                item.get("link"))
    found = gap.get("found") or {}
    return {"idea": idea_text, "ideaId": idea_id, "date": day, "elapsed": budget.get("elapsed"),
            "budget": budget, "lanes": lanes,
            "found": {"exists": found.get("exists", 0), "dead": found.get("dead", 0),
                      "unchecked": found.get("unchecked", 0)},
            "searched": gap.get("searched") or {},
            "asking": {"people": asking.get("people", 0), "requests": asking.get("requests", 0),
                       "window": asking.get("window"),
                       "sources": {k: {"state": v.get("state"), "rows": v.get("rows")}
                                   for k, v in (asking.get("sources") or {}).items()}},
            "alreadyOurs": [r.get("full_name") for r in (parts.get("already_ours") or {}).get("repos") or []],
            "evidence": evidence,
            **{key: answer[key] for key in ("sanity", "decomposition") if key in answer}}


class CheckRunner:
    """One idea check at a time, run as the real command in the background."""

    def __init__(self, studio, settings_path, command=None):
        self.studio = studio
        self.settings_path = settings_path
        self.command = command or [sys.executable, os.path.join(_SCRIPT_DIR, "gitradar-index.py")]
        self.lock = threading.Lock()
        self.jobs = {}
        self.running = None

    def start(self, text, idea_id, decompose=False):
        if not isinstance(decompose, bool):
            raise StudioError(400, "decompose must be true or false")
        if not isinstance(text, str) or not text.strip() or len(text) > 2000:
            raise StudioError(400, "describe the idea in a sentence (2,000 characters at most)")
        if idea_id is not None and not isinstance(idea_id, str):
            raise StudioError(400, "the idea id must be text")
        with self.lock:
            if self.running and self.jobs[self.running]["state"] == "running":
                raise StudioError(409, "a check is already running; wait for it to finish")
            job_id = secrets.token_hex(6)
            job = {"id": job_id, "state": "running", "idea": text.strip(), "ideaId": idea_id,
                   "started": datetime.now(timezone.utc).isoformat(), "error": None, "check": None}
            self.jobs[job_id] = job
            self.running = job_id
        job["decompose"] = decompose or self.studio.settings.get("decompose.enabled", False)
        threading.Thread(target=self._run, args=(job,), daemon=True).start()
        return dict(job)

    def _run(self, job):
        import subprocess
        argv = self.command + ["idea-check", job["idea"], "--json"]
        if job["decompose"]:
            argv.append("--decompose")
        if self.settings_path:
            argv += ["--settings", self.settings_path]
        try:
            done = subprocess.run(argv, capture_output=True, text=True, timeout=CHECK_TIMEOUT,
                                  stdin=subprocess.DEVNULL)
            if done.returncode != 0:
                tail = (done.stderr or done.stdout or "").strip().splitlines()[-1:] or ["no output"]
                raise RuntimeError(f"the check stopped (exit {done.returncode}): {tail[0][:300]}")
            answer = json.loads(done.stdout)
            record = check_record(answer, job["idea"], job["ideaId"], date.today().isoformat())
            self.studio.save_check(record)
            job.update(state="done", check=record)
        except subprocess.TimeoutExpired:
            job.update(state="failed", error=f"the check took longer than {CHECK_TIMEOUT} seconds and was stopped")
        except (ValueError, RuntimeError, OSError, StudioError) as error:
            job.update(state="failed", error=str(error))

    def status(self, job_id):
        job = self.jobs.get(job_id)
        if job is None:
            raise StudioError(404, "no such check")
        return dict(job)


# ── The page ──────────────────────────────────────────────────────────────

FONTS = (("Geist", "geist-sans-latin-400-normal.woff2", 400), ("Geist", "geist-sans-latin-500-normal.woff2", 500),
         ("Geist", "geist-sans-latin-600-normal.woff2", 600), ("Geist Mono", "geist-mono-latin-400-normal.woff2", 400))
LOOK = "ember"


def font_face(face, filename, weight):
    import base64
    with open(os.path.join(ASSET_DIR, "fonts", filename), "rb") as handle:
        encoded = base64.b64encode(handle.read()).decode()
    return (f"@font-face{{font-family:'{face}';font-style:normal;font-weight:{weight};font-display:block;"
            f"src:url(data:font/woff2;base64,{encoded}) format('woff2')}}")


def build_page(data, state, token):
    """One self-contained page: fonts, icons, the live data and the owner's studio file inline."""
    css = read_text(os.path.join(WEB_DIR, "styles.css"))
    css += "\n" + read_text(os.path.join(WEB_DIR, "_fx.css")) + "\n" + read_text(os.path.join(WEB_DIR, LOOK + ".css"))
    js_dir = os.path.join(WEB_DIR, "js")
    js = "\n".join(f"// ---- {name}\n" + read_text(os.path.join(js_dir, name))
                   for name in sorted(os.listdir(js_dir)) if name.endswith(".js"))
    js += "\n" + read_text(os.path.join(WEB_DIR, "_fx.js")) + "\n" + read_text(os.path.join(WEB_DIR, LOOK + ".js"))
    icons = read_text(os.path.join(ASSET_DIR, "icons", "icons.json"))

    def inline(value):
        # Text from repos and private notes sits inside a <script> here, so no tag may survive in it.
        return json.dumps(value, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")

    boot = (f"window.GR_DATA={inline(data)};window.GR_ICONS={icons};"
            f"window.GR_STATE={inline(state)};window.GR_API={inline({'token': token})};")
    template = read_text(os.path.join(WEB_DIR, "template.html"))
    slots = {"FONTS": "\n".join(font_face(*f) for f in FONTS), "CSS": css, "DATA": boot, "JS": js}
    return re.sub(r"/\*(FONTS|CSS|DATA|JS)\*/", lambda match: slots[match[1]], template)


# ── The server ────────────────────────────────────────────────────────────

class Handler(BaseHTTPRequestHandler):
    server_version = "GitRadarStudio/1"
    studio = None
    checks = None
    agent = None
    token = None
    port = None

    def log_message(self, format, *args):  # noqa: A002 - quiet; errors are printed where they happen
        pass

    def _header(self, name):
        """A header of the request this server received (the studio makes no outbound call)."""
        return self.headers.get(name)

    def _sandboxed_api(self, path):
        """A request from the studio page shown in a sandboxed frame (Hermes Desktop's SandboxedFrame).

        A sandboxed page has an opaque origin, so its calls back to this server are cross-origin and
        carry `Origin: null`. Only the /api/ answers are opened to that origin; the page itself never
        is, so the per-page token stays where it was: a sandboxed page anywhere else can reach /api/,
        but every read of private data and every write still needs that token, which it cannot learn."""
        return path.startswith("/api/") and self._header("Origin") == "null"

    def _host_ok(self):
        host = (self._header("Host") or "").lower()
        return host in {f"127.0.0.1:{self.port}", f"localhost:{self.port}"}

    def _send(self, status, body, kind="application/json; charset=utf-8"):
        raw = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        if getattr(self, "_cors", False):
            self.send_header("Access-Control-Allow-Origin", "null")
            self.send_header("Vary", "Origin")
        self.end_headers()
        self.wfile.write(raw)

    def _json(self, status, value):
        self._send(status, json.dumps(value, ensure_ascii=False))

    def _body(self):
        length = int(self._header("Content-Length") or 0)
        if length > BODY_MAX_BYTES:
            raise StudioError(413, "request too large")
        try:
            return json.loads(self.rfile.read(length).decode("utf-8") or "null")
        except ValueError:
            raise StudioError(400, "the request body is not JSON")

    def _guard_write(self):
        if self._header("X-GitRadar-Studio") != self.token:
            raise StudioError(403, "this write did not come from the studio page")
        if (self._header("Content-Type") or "").split(";")[0].strip() != "application/json":
            raise StudioError(415, "send JSON")

    def _handle(self, method):
        if not self._host_ok():
            return self._json(421, {"error": "wrong host"})
        path = urlsplit(self.path).path
        self._cors = self._sandboxed_api(path)
        try:
            if method == "GET" and path in ("/", "/index.html"):
                page = build_page(self.studio.data(), self.studio.state(), self.token)
                return self._send(200, page, "text/html; charset=utf-8")
            if method == "GET" and path == "/api/health":
                return self._json(200, {"ok": True})
            if path.startswith("/api/") and method == "GET":
                if self._header("X-GitRadar-Studio") != self.token:
                    raise StudioError(403, "this read did not come from the studio page")
                if path == "/api/data":
                    return self._json(200, self.studio.data())
                if path == "/api/map/neighbors":
                    target = parse_qs(urlsplit(self.path).query).get("target", [""])[0]
                    return self._json(200, self.studio.map_neighbors(target))
                if path == "/api/map":
                    return self._json(200, self.studio.landscape_data())
                if path == "/api/state":
                    return self._json(200, self.studio.state())
                if path.startswith("/api/check/"):
                    return self._json(200, self.checks.status(path.rsplit("/", 1)[1]))
                if path == "/api/library":
                    query = parse_qs(urlsplit(self.path).query).get("q", [""])[0]
                    return self._json(200, {"pages": self.studio.library_search(query)})
                if path == "/api/sanity":
                    target = parse_qs(urlsplit(self.path).query).get("target", [""])[0]
                    if not target.strip() or len(target) > 300:
                        raise StudioError(400, "provide a target of 1 to 300 characters")
                    return self._json(200, self.studio.sanity_check(target))
                if path == "/api/marks":
                    return self._json(200, {"marks": self.studio.marks(), "summary": self.studio.mark_summary()})
            if method in ("PUT", "POST") and path.startswith("/api/"):
                self._guard_write()
                body = self._body()
                if method == "POST" and path == "/api/local-installs/refresh":
                    if not isinstance(body, dict):
                        raise StudioError(400, "send an object")
                    return self._json(200, self.studio.refresh_installs())
                if method == "PUT" and path == "/api/state":
                    return self._json(200, self.studio.save_state(body))
                if method == "POST" and path == "/api/check":
                    if not isinstance(body, dict):
                        raise StudioError(400, "send an object")
                    return self._json(202, self.checks.start(body.get("text"), body.get("ideaId"),
                                                             body.get("decompose", False)))
                if method == "PUT" and path == "/api/settings":
                    if not isinstance(body, dict):
                        raise StudioError(400, "send an object")
                    return self._json(200, self.studio.edit_settings(body.get("changes")))
                if method == "POST" and path == "/api/idea":
                    if not isinstance(body, dict):
                        raise StudioError(400, "send an object")
                    return self._json(201, self.studio.create_idea(body.get("title"), body.get("pitch"),
                                                                   body.get("problem")))
                if method == "POST" and path == "/api/idea/remove":
                    if not isinstance(body, dict):
                        raise StudioError(400, "send an object")
                    return self._json(200, self.studio.remove_idea(body.get("id")))
                if method == "POST" and path == "/api/agent":
                    if not isinstance(body, dict):
                        raise StudioError(400, "send an object")
                    return self._json(200, self.agent.ask(body.get("question"), str(body.get("scope") or "")[:300],
                                                          body.get("context")))
                routes = {
                    "/api/map/regions": self.studio.save_region,
                    "/api/map/dream": self.studio.dream,
                    "/api/map/dream/dismiss": self.studio.dismiss_dream,
                    "/api/actions": lambda b: self.studio.upsert_action(b, agent=self.agent),
                    "/api/actions/update": self.studio.update_action,
                    "/api/handoff": lambda b: self.agent.file_handoff(b.get("intent"), b.get("payload", b)),
                    "/api/comparisons": self.studio.upsert_comparison,
                    "/api/comparisons/delete": self.studio.delete_comparison,
                }
                if method == "POST" and path in routes:
                    if not isinstance(body, dict):
                        raise StudioError(400, "send an object")
                    return self._json(200, routes[path](body))
                if method == "POST" and path == "/api/build":
                    if not isinstance(body, dict):
                        raise StudioError(400, "send an object")
                    idea = next((i for i in read_ideas(self.studio.ideas_dir) if i["id"] == body.get("ideaId")), None)
                    if idea is None:
                        raise StudioError(404, "no such idea")
                    steps = [str(x)[:300] for x in (body.get("steps") or [])][:30]
                    return self._json(200, {"task": self.agent.file_build(idea, steps)})
                if method == "POST" and path == "/api/library/merge":
                    if not isinstance(body, dict):
                        raise StudioError(400, "send an object")
                    return self._json(200, self.studio.merge_pages(body.get("keep"), body.get("drop")))
                if method == "POST" and path == "/api/library/unmerge":
                    if not isinstance(body, dict):
                        raise StudioError(400, "send an object")
                    return self._json(200, self.studio.undo_merge(body.get("plan")))
                if method == "POST" and path == "/api/mark":
                    if not isinstance(body, dict):
                        raise StudioError(400, "send an object")
                    return self._json(200, self.studio.change_mark(body))
            return self._json(404, {"error": "not found"})
        except StudioError as error:
            return self._json(error.status, {"error": str(error)})
        except Exception as error:  # a broken file must not take the server down
            print(f"{SCRIPT_NAME}: {method} {path}: {type(error).__name__}: {error}", file=sys.stderr)
            return self._json(500, {"error": f"{type(error).__name__}"})

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    def do_PUT(self):
        self._handle("PUT")

    def do_OPTIONS(self):
        """The pre-flight a sandboxed studio page sends before a call that carries the token."""
        path = urlsplit(self.path).path
        if not self._host_ok():
            return self._json(421, {"error": "wrong host"})
        if not self._sandboxed_api(path):
            return self._json(404, {"error": "not found"})
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "null")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-GitRadar-Studio")
        self.send_header("Access-Control-Max-Age", "600")
        self.send_header("Vary", "Origin")
        self.send_header("Content-Length", "0")
        self.end_headers()


def make_server(studio, port, token=None, checks=None, agent=None):
    handler = type("StudioHandler", (Handler,), {"studio": studio, "checks": checks,
                                                 "agent": agent or Agent(studio.settings),
                                                 "token": token or secrets.token_urlsafe(24)})
    server = ThreadingHTTPServer(("127.0.0.1", port), handler)
    handler.port = server.server_address[1]
    return server


def parse_args(argv):
    args = argv[1:]
    if not args or args[0] in ("-h", "--help"):
        print(__doc__.strip())
        return None
    command, options = args[0], {"port": None}
    if command not in ("serve", "data"):
        raise SystemExit(f"{SCRIPT_NAME}: unknown command {command!r} (serve or data)")
    rest = args[1:]
    while rest:
        flag = rest.pop(0)
        if flag == "--port" and rest:
            try:
                options["port"] = int(rest.pop(0))
            except ValueError:
                raise SystemExit(f"{SCRIPT_NAME}: --port needs a number")
        elif flag == "--settings" and rest:
            rest.pop(0)  # the radar module reads it from sys.argv
        else:
            raise SystemExit(f"{SCRIPT_NAME}: unexpected {flag!r}")
    return command, options


def main(argv):
    parsed = parse_args(argv)
    if parsed is None:
        return 0
    command, options = parsed
    radar = load_radar_module()
    studio = Studio(radar)
    if command == "data":
        print(json.dumps(studio.data(), ensure_ascii=False))
        return 0
    port = options["port"] if options["port"] is not None else radar.SETTINGS["studio.port"]
    settings_path = radar.SETTINGS_PATH and os.path.abspath(radar.SETTINGS_PATH)
    server = make_server(studio, port, checks=CheckRunner(studio, settings_path))
    print(f"GitRadar Studio: http://127.0.0.1:{server.server_address[1]}/", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
