"""Offline rejection checks. Only genuine renames share verdicts."""

import heapq
import json
import math
import operator
import re
import sqlite3
import struct
from collections import defaultdict
from contextlib import closing
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import unquote, urlsplit

from gitradar_signals_core import (
    COLLAPSING_KINDS, STOPWORDS, alias_map, canonical_subject_key, parse_subject_key, repo_name, utc_time,
)

RENAME = "renamed_or_transferred"
QUARANTINE = "suspected_impersonator"
RELATED = (COLLAPSING_KINDS - {RENAME}) | {"meaningful_fork", QUARANTINE}
MAX_ADOPTED_ALTERNATIVES = 5
RESERVED_OWNERS = set("""
topics orgs organizations settings sponsors marketplace explore trending collections events
notifications login signup join search about pricing features security enterprise codespaces
copilot issues pull pulls gist
""".split())


def _target_key(raw):
    if not isinstance(raw, str) or not raw.isprintable() or re.search(r"\s", raw):
        return None
    if raw.lower().startswith(("skills.sh/", "www.skills.sh/", "github.com/", "www.github.com/")):
        raw = "https://" + raw
    if not raw.lower().startswith(("http://", "https://")):
        repo, _, path = raw.partition("::")
        if ":" in path:
            return None
        return canonical_subject_key(re.sub(r"(?i)\.git$", "", repo) + raw[len(repo):])

    url = urlsplit(raw)
    host = url.netloc.lower()
    parts = [unquote(part, errors="strict") for part in url.path[1:].removesuffix("/").split("/")]
    if len(parts) < 2 or any(
        part in ("", ".", "..") or re.search(r"[\s:/\\]", part) or not part.isprintable()
        for part in parts
    ):
        return None
    owner, name, *rest = parts
    repo = re.sub(r"(?i)\.git$", "", f"{owner}/{name}")
    if host in ("skills.sh", "www.skills.sh") and len(rest) == 1:
        return canonical_subject_key(f"{repo}::{rest[0]}")
    if host not in ("github.com", "www.github.com") or owner.lower() in RESERVED_OWNERS:
        return None
    if not rest or (len(rest) == 2 and rest[0] == "tree"):
        return canonical_subject_key(repo)
    if len(rest) < 3 or rest[0] not in ("tree", "blob"):
        return None
    path = rest[2:]
    if rest[0] == "blob" and path[-1].lower() == "skill.md":
        path.pop()
    return canonical_subject_key(f"{repo}::{'/'.join(path)}" if path else repo)


def normalize_sanity_target(raw: str) -> dict:
    try:
        key = _target_key(raw)
    except ValueError:
        key = None
    repo, path = parse_subject_key(key) or (None, None)
    return dict(raw=raw, normalized_key=key, repo_norm=repo, subdir=path,
                kind="subject" if path else "repo" if repo else "invalid",
                error=None if key else "Invalid repository or subject")


def _records(value):
    if not isinstance(value, dict):
        return {}
    return {k: v for k, v in value.items() if isinstance(k, str) and isinstance(v, dict)}


def _valid_deferral(entry):
    until = entry.get("until")
    trigger = entry.get("on_activity", "none")
    if until not in (None, ""):
        try:
            if date.fromisoformat(until).isoformat() != until:
                return False
        except (TypeError, ValueError):
            return False
    return (trigger in ("none", "any_push", "substantive_update") and (bool(until) or trigger != "none")
            and all(entry.get(k) is None or isinstance(entry[k], str)
                    for k in ("baseline_pushed_at", "baseline_activity_changed_at"))
            and all(isinstance(entry.get(k, ""), str) for k in ("reason", "created_at", "updated_at")))


def _raw_marks(outcomes):
    # Discover is a CLI with import-time settings and exits. Mirror its legacy
    # event ordering and preference for interactive verdicts without running it.
    marks, ranks, events = {}, {}, []
    for key, event in _records(outcomes.get("events")).items():
        name, _, state = key.rpartition("|")
        name = event.get("finding") or name
        finding = canonical_subject_key(name.strip()) if isinstance(name, str) else None
        state = event.get("state") or state
        if finding and state in ("useful", "irrelevant", "investigate", "tried", "already-known"):
            stamp = str(event.get("last_at") or event.get("first_at") or "")
            when = utc_time(stamp) or datetime.min.replace(tzinfo=timezone.utc)
            events.append((when, stamp, finding, state, event))

    for when, stamp, key, state, event in sorted(events, key=lambda row: row[:2]):
        mark = marks.setdefault(key, {})
        mark["at"] = stamp
        if event.get("note"):
            mark["note"] = str(event["note"])
        if state in ("useful", "irrelevant"):
            rank = (event.get("source") in ("studio", "idea-check"), when)
            if key not in ranks or rank >= ranks[key]:
                ranks[key] = rank
                mark["verdict"] = state
                mark["verdict_at"] = stamp
    for key, entry in _records(outcomes.get("notes")).items():
        if canonical_subject_key(key) and (key in marks or entry.get("text")):
            mark = marks.setdefault(key, {})
            mark["note"] = str(entry.get("text") or "")
            mark["at"] = mark.get("at") or entry.get("updated_at")
    for key, entry in _records(outcomes.get("deferrals")).items():
        if canonical_subject_key(key) == key and _valid_deferral(entry):
            mark = marks.setdefault(key, {})
            mark["deferral"] = entry
            mark["at"] = mark.get("at") or entry.get("updated_at") or entry.get("created_at")
    return marks


def _valid_meta_time(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 64:
        return False
    try:
        return datetime.fromisoformat(value).tzinfo is not None
    except ValueError:
        return False


def _raw_meta(outcomes, marks):
    result = {}
    for key, entry in _records(outcomes.get("verdict_meta")).items():
        sha, pushed = entry.get("head_sha"), entry.get("pushed_at")
        if (entry.keys() <= {"head_sha", "pushed_at", "reason_code", "verdict", "recorded_at"}
                and canonical_subject_key(key) == key
                and entry.get("verdict") in ("useful", "irrelevant")
                and marks.get(key, {}).get("verdict") == entry["verdict"]
                and _valid_meta_time(entry.get("recorded_at"))
                and (sha is None or isinstance(sha, str) and re.fullmatch("[a-fA-F0-9]{7,64}", sha))
                and (pushed is None or _valid_meta_time(pushed))
                and entry.get("reason_code") in (None, "maturity", "off_topic", "security_concern",
                                                  "duplicate", "superseded", "other")):
            result[key] = entry
    return result


def _recorded(mark, meta):
    dates = [meta.get("recorded_at"), mark.get("verdict_at")]
    if "verdict_at" not in mark:
        dates.extend((mark.get("last_at"), mark.get("at")))
    return max(filter(None, map(utc_time, dates)), default=None)


def _head_changed(before, after):
    if not before or not after:
        return False
    a, b = str(before).lower(), str(after).lower()
    if all(re.fullmatch("[0-9a-f]{7,64}", sha) for sha in (a, b)):
        return not (a.startswith(b) or b.startswith(a))
    return a != b


def evaluate_staleness(mark_record, verdict_meta, signal_row, *, now=None, stale_days=90) -> tuple[bool, str]:
    mark, meta, row = mark_record or {}, verdict_meta or {}, signal_row or {}
    if row.get("lineage_kind") == QUARANTINE:
        return False, "quarantined"
    if meta.get("reason_code") in ("off_topic", "security_concern"):
        return False, meta["reason_code"]
    recorded = _recorded(mark, meta)
    today = datetime.now(timezone.utc) if now is None else utc_time(now)
    if not recorded or not today:
        return False, "unknown age"
    if (today - recorded).days < stale_days:
        return False, "recent rejection"

    changed = utc_time(row.get("activity_changed_at"))
    # Legacy snapshots report the activity kind without a change timestamp.
    if row.get("activity_kind") == "substantive_update" and (
            "activity_changed_at" not in row or changed and changed > recorded):
        return True, "substantive update"
    if _head_changed(meta.get("head_sha"), row.get("head_sha")):
        return True, "head SHA changed"
    pushed = utc_time(row.get("pushed_at"))
    if pushed and pushed > (utc_time(meta.get("pushed_at")) or recorded):
        return True, "newer push"
    return False, "no update"


def _identity_groups(signals, aliases):
    # Resolved lineage can replace a rename with the new name's fork edge.
    # A stable GitHub ID survives that rewrite and never belongs to the upstream.
    ids = {name: value for name, row in signals.items()
           if type(value := row.get("github_repo_id")) is int and value > 0 and "::" not in name}
    edges = dict(signals)
    for old, new in (aliases or {}).items():
        same_id = old in ids and ids[old] == ids.get(new)
        if same_id or signals.get(old, {}).get("lineage_kind") in (None, RENAME):
            edges[old] = dict(lineage_kind=RENAME, canonical_repo=new)
    for name, number in ids.items():
        target = repo_name(edges[name].get("canonical_repo"))
        if target in ids and ids[target] != number:
            edges.pop(name)

    resolved = alias_map(edges)
    # An unnamed intermediate can join two conflicting IDs. In that case
    # retain the ID groups and discard the ambiguous rename chain.
    terminal_ids = defaultdict(set)
    for name, number in ids.items():
        terminal_ids[resolved.get(name, name)].add(number)
    resolved = {name: end for name, end in resolved.items() if len(terminal_ids[end]) <= 1}
    groups = defaultdict(list)
    for name in sorted(ids.keys() | resolved.keys() | set(resolved.values())):
        end = resolved.get(name, name)
        numbers = terminal_ids[end]
        group = next(iter(numbers)) if len(numbers) == 1 else ids.get(name, end)
        groups[group].append(name)
    return resolved, {name: group for group in groups.values() for name in group}


class _Evidence:
    """Resolve identity once for all rows and alternatives in an answer."""

    def __init__(self, marks, signals, aliases):
        self.marks = _records(marks)
        self.signals = _records(signals)
        self.aliases, self.names = _identity_groups(self.signals, aliases)

    def identities(self, key):
        repo, _, path = key.partition("::")
        current = self.aliases.get(repo, repo)
        suffix = "::" + path if path else ""
        return list(dict.fromkeys([key, current + suffix, *(n + suffix for n in self.names.get(repo, ()))]))

    def match(self, key):
        names = self.identities(key)
        for verdict in ("irrelevant", "useful"):
            for name in names:
                if self.marks.get(name, {}).get("verdict") == verdict:
                    return name
        return next((n for n in names if n in self.marks), key)

    def signal(self, key):
        repo = key.partition("::")[0]
        row = self.signals.get(repo, {})
        current = self.signals.get(self.aliases.get(repo), {})
        specific = self.signals.get(key, {})
        merged = {**row, **current, **specific} if key != repo else {**row, **current}
        names = set(self.identities(repo)) | set(self.identities(key))
        rows = [self.signals.get(name, {}) for name in names]
        if any(r.get("lineage_kind") == QUARANTINE for r in rows):
            merged["lineage_kind"] = QUARANTINE
        if any(r.get("is_archived") == 1 for r in rows):
            merged["is_archived"] = 1
        return merged

    def eligible(self, key):
        row = self.signal(key)
        if row.get("lineage_kind") == QUARANTINE or row.get("is_archived") == 1:
            return False
        repo, _, path = key.partition("::")
        own = self.marks.get(self.match(key), {}).get("verdict")
        parent = self.marks.get(self.match(repo), {}).get("verdict") if path else None
        return own != "irrelevant" and (not path or own == "useful" or parent != "irrelevant")


def make_evidence(marks, signals_map, aliases=None):
    """Build once per marks and signals snapshot for bulk holding checks."""
    return _Evidence(marks, signals_map, aliases)


def is_eligible_positive(key, *, marks=None, signals_map=None, aliases=None, evidence=None) -> bool:
    if evidence is None:
        if marks is None or signals_map is None:
            raise TypeError("provide evidence or both marks and signals_map")
        evidence = make_evidence(marks, signals_map, aliases)
    elif marks is not None or signals_map is not None or aliases is not None:
        raise TypeError("do not combine evidence with marks, signals_map or aliases")
    key = canonical_subject_key(key)
    return bool(key and evidence.eligible(key))


def _install(installs, key):
    row = installs.get("repos", installs).get(key)
    if row:
        return row.get("status") if isinstance(row, dict) else row
    if key.split("/")[-1] in installs.get("overlaps", {}):
        return "possible_overlap"


def _unit_vector(blob):
    if not isinstance(blob, bytes) or not blob or len(blob) % 4:
        return ()
    values = struct.unpack(f"<{len(blob) // 4}f", blob)
    norm = math.hypot(*values)
    if not norm or not math.isfinite(norm):
        return ()
    return tuple(n / norm for n in values)


def _query(db, sql, params=()):
    # Older or incomplete indexes may have only one search lane.
    try:
        yield from db.execute(sql, params)
    except sqlite3.Error:
        return


def _needs_search(report):
    return (report["state"] in ("rejected", "quarantined")
            or (report["exact_match"] or {}).get("verdict") == "irrelevant"
            or any(row["verdict"] == "irrelevant" for row in report["repo_or_child_matches"]))


class _Index:
    """One read-only connection and one vector snapshot per answer."""

    def __init__(self, path):
        self.db = None
        self.sources = {}
        self.vectors = None
        if path:
            try:
                uri = Path(path).absolute().as_uri() + "?mode=ro"
                self.db = sqlite3.connect(uri, uri=True, timeout=0.2)
            except (OSError, sqlite3.Error, ValueError):
                return
            self.sources = dict(_query(self.db, "SELECT full_name, sources FROM repos"))

    def close(self):
        if self.db is not None:
            self.db.close()

    def candidates(self, key):
        if self.db is None:
            return
        sql = "SELECT body FROM items_fts WHERE kind='repo' AND key=?"
        body = next(_query(self.db, sql, (key,)), ("",))[0]
        words = re.findall(r"[^\W_]{3,}", f"{key.split('/')[-1]} {str(body)[:500]}".lower())
        terms = list(dict.fromkeys(word for word in words if word not in STOPWORDS))[:12]
        if terms:
            query = " OR ".join(f'"{term}"' for term in terms)
            sql = "SELECT key FROM items_fts WHERE kind='repo' AND items_fts MATCH ? ORDER BY rank, key LIMIT 25"
            for name, in _query(self.db, sql, (query,)):
                yield name, "fts"

        if self.vectors is None:
            self.vectors = {name: _unit_vector(blob) for name, blob in
                            _query(self.db, "SELECT key, vector FROM repo_vectors") if isinstance(name, str)}
        target = self.vectors.get(key)
        if not target:
            return
        scores = ((sum(map(operator.mul, target, other)), name)
                  for name, other in self.vectors.items() if len(other) == len(target))
        for score, name in heapq.nsmallest(25, scores, key=lambda pair: (-pair[0], pair[1])):
            if score >= 0.45:
                yield name, "cosine"


def _studio_candidates(identities, comparisons):
    for row in comparisons or ():
        relation = row.get("relation")
        if relation == "supersedes" and canonical_subject_key(row.get("target")) in identities:
            winner = row.get("subject")
        elif relation == "competes_with" and any(
                canonical_subject_key(name) in identities for name in row.get("repos", ())):
            winner = row.get("winner")
            if canonical_subject_key(winner) not in map(canonical_subject_key, row["repos"]):
                continue
        else:
            continue
        yield winner, relation


def _alternatives(report, evidence, comparisons, installs, index):
    key = report["normalized_key"]
    identities = evidence.identities(key)
    search = index is not None and _needs_search(report)

    def candidates():
        yield from _studio_candidates(identities, comparisons)
        if search:
            yield from index.candidates(key)

    result = []
    seen = set(identities)
    for raw, lane in candidates():
        name = canonical_subject_key(raw)
        if not name or name in seen or not evidence.eligible(name):
            continue
        mark = evidence.marks.get(evidence.match(name), {})
        signal = evidence.signal(name)
        source = signal.get("sources", mark.get("sources", ()))
        if search:
            source = index.sources.get(name, source)
        status = _install(installs, name) or signal.get("install_status")
        if mark.get("verdict") == "useful":
            trusted = "useful"
        elif "library" in re.findall(r"[\w-]+", str(source).lower()):
            trusted = "library"
        elif status in ("installed", "cloned"):
            trusted = status
        else:
            continue
        result.append(dict(finding=name, source=trusted, via=lane))
        seen.update(evidence.identities(name))
        if len(result) == MAX_ADOPTED_ALTERNATIVES:
            break
    return result


def _attach_alternatives(reports, evidence, comparisons, installs, index_db_path, deadline_left):
    def has_time():
        if deadline_left is None:
            return True
        return (deadline_left() if callable(deadline_left) else deadline_left) > 0.15

    path = index_db_path if has_time() and any(map(_needs_search, reports)) else None
    with closing(_Index(path)) as index:
        for report in reports:
            if report["normalized_key"]:
                available = index if path and has_time() else None
                report["adopted_alternatives"] = _alternatives(report, evidence, comparisons, installs or {}, available)


def _subjects(subjects_map):
    if isinstance(subjects_map, tuple):
        subjects_map = subjects_map[1]
    result = {}
    for key, value in (subjects_map or {}).items():
        for row in value if isinstance(value, list) else [value]:
            if isinstance(row, dict) and (name := canonical_subject_key(row.get("subject_key", key))):
                result[name] = row
    return result


def _finding(key, evidence, metadata, now, stale_days):
    name = evidence.match(key)
    permanent = None
    if evidence.marks.get(name, {}).get("verdict") == "irrelevant":
        rejected = [n for n in evidence.identities(key)
                    if evidence.marks.get(n, {}).get("verdict") == "irrelevant"]
        earliest = datetime.min.replace(tzinfo=timezone.utc)
        name = max(rejected, key=lambda n: _recorded(evidence.marks[n], metadata.get(n, {})) or earliest)
        permanent = next((reason for n in rejected
                          if (reason := metadata.get(n, {}).get("reason_code")) in ("off_topic", "security_concern")),
                         None)
    mark = evidence.marks.get(name, {})
    meta = metadata.get(name, {})
    signal = evidence.signal(key)
    recorded = _recorded(mark, meta)
    verdict = mark.get("verdict")
    stale, reason = False, "no rejection"
    if permanent:
        reason = permanent
    elif verdict == "irrelevant":
        stale, reason = evaluate_staleness(mark, meta, signal, now=now, stale_days=stale_days)
    flags = signal.get("caution_flags")
    if flags is None:
        try:
            flags = json.loads(signal.get("caution_flags_json") or "[]")
        except (ValueError, TypeError, RecursionError):
            flags = []
    return dict(finding=name, verdict=verdict, reason_code=meta.get("reason_code"), deferral=mark.get("deferral"),
                note=mark.get("note"), recorded_at=recorded.isoformat() if recorded else None,
                age_days=(now - recorded).days if now and recorded else None,
                head_sha=meta.get("head_sha"), stale_recheck_suggested=stale, stale_reason=reason,
                lineage_kind=RENAME if name != key else signal.get("lineage_kind"),
                is_archived=signal.get("is_archived") == 1,
                caution_flags=flags if isinstance(flags, list) else [])


def _warns(row):
    return (row["verdict"] == "irrelevant" or row["is_archived"] or row["caution_flags"]
            or row["lineage_kind"] == QUARANTINE)


def _related(key, repo, evidence, relations, installs):
    result = []
    for name, signal in evidence.signals.items():
        kind = signal.get("lineage_kind")
        if kind not in RELATED:
            continue
        for field in ("canonical_repo", "parent_repo"):
            other = repo_name(signal.get(field))
            if other and name != other and repo in (name, other):
                finding = other if repo == name else name
                item = dict(finding=finding, lineage_kind=kind)
                if item not in result:
                    result.append(item)
    for edge in relations or ():
        source, target = edge.get("source_key"), edge.get("target_key")
        if key in (source, target) and edge.get("relation_type") in ("redirects_to", "substitutes"):
            result.append(dict(edge, finding=target if key == source else source))
    if _install(installs, repo) == "possible_overlap":
        result.append(dict(finding=repo, install_status="possible_overlap"))
    return result


def _report(target, evidence, metadata, subjects, relations, installs, now, stale_days):
    parsed = normalize_sanity_target(target)
    key, repo, path = parsed["normalized_key"], parsed["repo_norm"], parsed["subdir"]
    if path and "/" not in path and key not in subjects and key not in evidence.marks:
        matches = [name for name, row in subjects.items() if name.startswith(repo + "::")
                   and (row.get("leaf_slug") == path or name.endswith("/" + path))]
        if len(matches) == 1:
            key = matches[0]
            path = key.partition("::")[2]
    family, related = [], []
    report = dict(target=target, normalized_key=key, repo_norm=repo, subdir=path,
                  state="invalid", eligible_positive=False, stale_recheck_suggested=False,
                  exact_match=None, repo_or_child_matches=family, related_matches=related,
                  adopted_alternatives=[])
    if not key:
        return report

    def finding(item):
        return _finding(item, evidence, metadata, now, stale_days)

    exact = finding(key)
    signal = evidence.signal(key)
    if exact["finding"] in evidence.marks or _warns(exact) or signal.get("lineage_kind") == RENAME:
        report["exact_match"] = exact
    if path:
        parent = finding(repo)
        if parent["finding"] in evidence.marks or _warns(parent):
            family.append(parent)

    related.extend(_related(key, repo, evidence, relations, installs))
    prefixes = tuple(name + "::" for name in evidence.identities(repo))
    children = {repo + "::" + name.partition("::")[2] for name in subjects.keys() | evidence.marks.keys()
                if name.startswith(prefixes)}
    for child in sorted(children):
        if child == key:
            continue
        row = finding(child)
        subject = next((subjects[n] for n in evidence.identities(child) if n in subjects), None)
        if subject is not None:
            row["description"] = subject.get("description")
        # An old mark alone cannot prove a child still belongs to this tree.
        if path or subject is None:
            related.append(row)
        elif row["finding"] in evidence.marks or _warns(row):
            family.append(row)

    if signal.get("lineage_kind") == QUARANTINE:
        state = "quarantined"
    elif exact["verdict"] == "irrelevant":
        state = "rejected"
    elif _warns(exact) or any(map(_warns, family)):
        state = "warn"
    else:
        state = "clear"
    report.update(state=state, eligible_positive=evidence.eligible(key),
                  stale_recheck_suggested=exact["stale_recheck_suggested"])
    return report


def run_sanity_check(target, *, outcomes=None, signals=None, marks=None, verdict_meta=None,
                     signals_map=None, subjects_map=None, relations=None, installs=None,
                     comparisons=None, index_db_path=None, aliases=None, now=None, stale_days=90, deadline_left=None) -> dict:
    outcomes = outcomes if isinstance(outcomes, dict) else {}
    evidence = _Evidence(_raw_marks(outcomes) if marks is None else marks,
                         signals if signals_map is None else signals_map, aliases)
    metadata = _raw_meta(outcomes, evidence.marks) if verdict_meta is None else _records(verdict_meta)
    today = datetime.now(timezone.utc) if now is None else utc_time(now)
    report = _report(target, evidence, metadata, _subjects(subjects_map), relations,
                     installs or {}, today, stale_days)
    _attach_alternatives([report], evidence, comparisons, installs, index_db_path, deadline_left)
    return report


def filter_idea_check_answer(answer, *, marks, verdict_meta=None, signals_map=None,
                             subjects_map=None, relations=None, installs=None, comparisons=None,
                             index_db_path=None, aliases=None, now=None, stale_days=90, deadline_left=None) -> dict | None:
    """Filter in place. Count each distinct target once across overlapping pools."""
    evidence = _Evidence(marks, signals_map, aliases)
    metadata, subjects = _records(verdict_meta), _subjects(subjects_map)
    today = datetime.now(timezone.utc) if now is None else utc_time(now)
    parts = answer["parts"]
    reports, filtered = {}, set()

    def keep(row, *, positive=False):
        name = row if isinstance(row, str) else row.get("full_name") or row.get("finding")
        key = normalize_sanity_target(name)["normalized_key"]
        if key not in reports:
            reports[key] = _report(name, evidence, metadata, subjects, relations,
                                   installs or {}, today, stale_days)
        report = reports[key]
        if (positive and not report["eligible_positive"]) or report["state"] in ("rejected", "quarantined"):
            filtered.add(key)
            return False
        return True

    for bucket in ("exists", "dead", "unchecked"):
        parts[bucket] = [row for row in parts[bucket] if keep(row)]
        parts["gap"]["found"][bucket] = len(parts[bucket])
    ours = parts["already_ours"]
    ours["repos"] = [row for row in ours["repos"] if keep(row, positive=True)]
    warnings = [report for report in reports.values() if report["state"] != "clear"]
    if not warnings:
        return None
    _attach_alternatives(warnings, evidence, comparisons, installs, index_db_path, deadline_left)
    return dict(checked=len(reports), warnings=warnings, filtered_count=len(filtered),
                stale_recheck_count=sum(row["stale_recheck_suggested"] for row in warnings))


def _plain(value):
    text = " ".join("".join(c if c.isprintable() else " " for c in str(value)).split())
    syntax = r"[&<>\\#*_\x60~|\[\]]|:(?=//)|(?<=www)\."
    return re.sub(syntax, lambda m: f"&#{ord(m[0])};", text, flags=re.IGNORECASE)


def render_sanity_markdown(sanity: dict) -> str:
    lines = ["## Prior rejections & sanity warnings"]
    for report in sanity.get("warnings", [sanity]):
        lines.append(f"- {_plain(report.get('target'))} — {_plain(report.get('state'))}")
        exact = report.get("exact_match")
        for label, rows in (("Exact", [exact] if exact else []),
                            ("Repository or child", report.get("repo_or_child_matches", [])),
                            ("Related", report.get("related_matches", [])),
                            ("Adopted alternative", report.get("adopted_alternatives", []))):
            for row in rows:
                fields = ("finding", "verdict", "reason_code", "note", "title", "description",
                          "lineage_kind", "relation_type", "install_status", "source", "via", "head_sha")
                details = [_plain(row[field]) for field in fields if row.get(field)]
                if row.get("age_days") is not None:
                    details.append(f"{_plain(row['age_days'])} days ago")
                if row.get("is_archived"):
                    details.append("archived")
                if row.get("caution_flags"):
                    details.append(_plain(row["caution_flags"]))
                if row.get("stale_recheck_suggested"):
                    details.append("recheck suggested (" + _plain(row.get("stale_reason")) + ")")
                lines.append(f"  - {label} — " + " · ".join(details))
    return "\n".join(lines) + "\n"
