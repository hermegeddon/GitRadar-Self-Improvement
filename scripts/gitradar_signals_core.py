"""Portable rules and storage for GitRadar's display-only repository signals."""

import hashlib
import json
import re
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit


SCHEMA = """
CREATE TABLE IF NOT EXISTS repo_signals (
    repo_norm                   TEXT PRIMARY KEY,
    -- Shared overview metadata (GraphQL overview provides key even for library rows)
    pushed_at                   TEXT,
    head_sha                    TEXT,
    default_branch              TEXT,
    repo_created_at             TEXT,
    stars                       INTEGER,
    is_fork                     INTEGER, -- 0 | 1 | NULL
    is_archived                 INTEGER, -- 0 | 1 | NULL
    has_license                 INTEGER, -- 0 | 1 | NULL
    license_spdx                TEXT,
    overview_checked_at         TEXT,
    overview_error              TEXT,
    -- #1 Vitality (batched GraphQL commit days)
    vitality_tier               TEXT,    -- active | new | maintained | gone-quiet | one-burst | unknown
    commit_days_total           INTEGER,
    commit_days_14d             INTEGER,
    commit_days_30d             INTEGER,
    last_commit_date            TEXT,    -- absolute UTC date; compute age at read time
    first_commit_date           TEXT,
    history_truncated           INTEGER, -- 0 | 1 | NULL
    author_count                INTEGER,
    vitality_checked_at         TEXT,
    vitality_error              TEXT,
    -- #2 Tree & credibility (cached by non-empty tree_pushed_at + tree_error IS NULL)
    tree_pushed_at              TEXT,
    tree_head_sha               TEXT,
    tree_truncated              INTEGER, -- 0 | 1 | NULL
    test_count                  INTEGER,
    script_count                INTEGER,
    skill_count                 INTEGER,
    plugin_manifest_count       INTEGER,
    commit_count                INTEGER,
    contributor_count           INTEGER,
    owner_created_at            TEXT,
    owner_followers             INTEGER,
    caution_flags_json          TEXT,    -- NULL when evidence incomplete; '[]' when measured clean
    star_farm_penalty           REAL NOT NULL DEFAULT 0.0,
    tree_checked_at             TEXT,
    tree_error                  TEXT,
    owner_checked_at            TEXT,
    owner_error                 TEXT,
    -- #5 Deterministic multi-axis scores & flags + nullable LLM slots
    relevance_score             REAL,
    readiness_score             REAL,
    platform_fit                TEXT,    -- windows-ok | linux-or-wsl | macos-only | unknown
    buy_in                      TEXT,    -- self-contained | paid-api | hardware | external-service | unknown
    rubric_version              TEXT,
    saturated                   INTEGER, -- nullable LLM slot
    execution_doubt             INTEGER, -- nullable LLM slot
    hook                        TEXT,    -- nullable LLM slot
    doubt                       TEXT,    -- nullable LLM slot
    -- #4 Pitch provenance diffing (Wave 1 sticky display-only; curated_* reserved for Wave 1.1 #4b)
    description_sha256          TEXT,
    readme_pitch_sha256         TEXT,
    baseline_description_text   TEXT,
    baseline_readme_pitch_text  TEXT,
    baseline_set_at             TEXT,
    description_ratio           REAL,
    readme_ratio                REAL,
    pitch_similarity            REAL,
    activity_kind               TEXT,    -- new | substantive_update | minor_or_code_push | unchanged
    activity_changed_at         TEXT,
    normalization_version       TEXT,
    pitch_checked_at            TEXT,
    pitch_error                 TEXT,
    curated_description_sha256  TEXT,    -- reserved for Wave 1.1 (#4b)
    curated_readme_pitch_sha256 TEXT,    -- reserved for Wave 1.1 (#4b)
    curated_at                  TEXT     -- reserved for Wave 1.1 (#4b)
);

CREATE TABLE IF NOT EXISTS weekly_activity (
    generation        TEXT NOT NULL,
    repo_norm         TEXT NOT NULL,
    pushed_at         TEXT,
    activity_kind     TEXT,
    pitch_similarity  REAL,
    description_ratio REAL,
    readme_ratio      REAL,
    recorded_at       TEXT NOT NULL,
    PRIMARY KEY (generation, repo_norm)
);
"""

# Explicit ownership also keeps future curation and model columns out of writes.
FAMILIES = {
    "overview": "pushed_at head_sha default_branch repo_created_at stars is_fork is_archived "
                "has_license license_spdx overview_checked_at overview_error",
    "vitality": "vitality_tier commit_days_total commit_days_14d commit_days_30d "
                "last_commit_date first_commit_date history_truncated author_count "
                "vitality_checked_at vitality_error",
    "tree": "tree_pushed_at tree_head_sha tree_truncated test_count script_count skill_count "
            "plugin_manifest_count commit_count contributor_count tree_checked_at tree_error",
    "owner": "owner_created_at owner_followers owner_checked_at owner_error",
    "pitch": "description_sha256 readme_pitch_sha256 baseline_description_text "
             "baseline_readme_pitch_text baseline_set_at description_ratio readme_ratio "
             "pitch_similarity activity_kind activity_changed_at normalization_version "
             "pitch_checked_at pitch_error",
    "scores": "caution_flags_json star_farm_penalty relevance_score readiness_score "
              "platform_fit buy_in rubric_version",
}


def _windows_mount(path):
    if re.match(r"^/mnt/[a-zA-Z](?:/|$)", str(path)):
        return True
    try:
        mounts = Path("/proc/self/mountinfo").read_text().splitlines()
    except OSError:
        return False
    for line in mounts:
        mount, _, info = line.partition(" - ")
        if info.startswith(("9p ", "drvfs ")):
            root = Path(mount.split()[4].replace(r"\040", " "))
            if path.is_relative_to(root):
                return True
    return False


def local_db_path(db_path, *, allow_9p_for_tests=False):
    path = Path(db_path).resolve()
    if sys.platform == "linux" and not allow_9p_for_tests and _windows_mount(path):
        raise ValueError("signals.db_path requires native local storage for SQLite WAL")
    return path


def open_writer(db_path, *, allow_9p_for_tests=False):
    path = local_db_path(db_path, allow_9p_for_tests=allow_9p_for_tests)
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA busy_timeout=5000")
        if db.execute("PRAGMA user_version").fetchone()[0] not in (0, 1):
            raise ValueError("unsupported signals schema version")
        if db.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
            raise ValueError("signals database requires WAL")
        db.executescript("BEGIN IMMEDIATE;\n" + SCHEMA + "\nPRAGMA user_version=1;\nCOMMIT;")
        return db
    except Exception:
        db.close()
        raise


def upsert_family(db, repo, family, values):
    """Write only supplied columns. For a failed fetch supply just its error."""
    if not values or not values.keys() <= set(FAMILIES[family].split()):
        raise ValueError("invalid signal family columns")
    columns = ", ".join(values)
    params = ", ".join("?" for _ in values)
    assignments = ", ".join(f"{key}=excluded.{key}" for key in values)
    db.execute(f"INSERT INTO repo_signals (repo_norm, {columns}) VALUES (?, {params}) "
               f"ON CONFLICT(repo_norm) DO UPDATE SET {assignments}", (repo, *values.values()))


def record_weekly(db, generation, repos, now):
    """Keep the first measured reading, allowing a retry to fill an outage gap."""
    db.executemany("""
        INSERT INTO weekly_activity
        SELECT ?, repo_norm, pushed_at, activity_kind, pitch_similarity,
               description_ratio, readme_ratio, ?
        FROM repo_signals WHERE repo_norm=?
        ON CONFLICT(generation, repo_norm) DO UPDATE SET
            pushed_at=excluded.pushed_at, activity_kind=excluded.activity_kind,
            pitch_similarity=excluded.pitch_similarity, description_ratio=excluded.description_ratio,
            readme_ratio=excluded.readme_ratio, recorded_at=excluded.recorded_at
        WHERE weekly_activity.activity_kind IS NULL
    """, ((generation, now, repo) for repo in repos))


def _query_map(db, query):
    return {row["repo_norm"]: dict(row) for row in db.execute(query)}


def _read_map(db_path, query):
    try:
        path = Path(db_path).resolve()
        if not path.is_file():
            return {}
        uri = "file:" + quote(path.as_posix(), safe="/:") + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            db.execute("PRAGMA query_only=ON")
            db.execute("PRAGMA busy_timeout=100")
            if db.execute("PRAGMA user_version").fetchone()[0] not in (0, 1):
                return {}
            db.row_factory = sqlite3.Row
            return _query_map(db, query)
    except (OSError, sqlite3.Error):
        return {}


def utc_time(value):
    if value is None:
        return None
    try:
        timestamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if timestamp.tzinfo is None:
            return timestamp.replace(tzinfo=timezone.utc)
        return timestamp.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


SIGNAL_COLUMNS = ", ".join(" ".join(FAMILIES.values()).split())
SIGNAL_QUERY = (f"SELECT repo_norm, {SIGNAL_COLUMNS}, saturated, execution_doubt, hook, "
                "doubt, curated_description_sha256, curated_readme_pitch_sha256, curated_at "
                "FROM repo_signals")


def _with_age(rows, stale_after_days, as_of):
    now = utc_time(as_of) if as_of is not None else datetime.now(timezone.utc)
    for row in rows.values():
        last = utc_time(row["last_commit_date"])
        checked = utc_time(row["vitality_checked_at"])
        row["days_since_last_commit"] = (now.date() - last.date()).days if last else None
        row["vitality_stale"] = checked is None or now - checked > timedelta(days=stale_after_days)
    return rows


def read_repo_signals_map(db_path, *, stale_after_days=21, as_of=None):
    """Return raw signal rows plus days_since_last_commit and vitality_stale."""
    return _with_age(_read_map(db_path, SIGNAL_QUERY), stale_after_days, as_of)


def load_previous(db, *, stale_after_days, as_of):
    """A writer must never mistake a failed read for missing pitch baselines."""
    return _with_age(_query_map(db, SIGNAL_QUERY), stale_after_days, as_of)


def repo_name(value):
    if not isinstance(value, str):
        return None
    value = value.strip().lower().removesuffix(".git")
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,38}/[a-z0-9_.-]{1,100}", value):
        return None
    if value.startswith("unknown/") or value.split("/")[1] in (".", ".."):
        return None
    return value


def resolve_library_repo(fields):
    """Resolve front matter in index order, never guessing from a page slug."""
    for key in ("title", "repo_full_name", "full_name", "repo"):
        name = repo_name(fields.get(key))
        if name:
            return name
    for key in ("upstream_url", "repo_url", "github_url", "url"):
        url = fields.get(key)
        if not url:
            continue
        if not isinstance(url, str):
            return None
        match = re.fullmatch(r"https?://github\.com/([^/?#]+/[^/?#]+)/?(?:[?#].*)?", url.strip(), re.I)
        return repo_name(match[1]) if match else None
    return None


def read_latest_weekly_activity(db_path):
    """Map repo names to rows from one snapshot, never a per-repo mix of weeks."""
    return _read_map(db_path, """
        SELECT generation, repo_norm, pushed_at, activity_kind, pitch_similarity,
               description_ratio, readme_ratio, recorded_at
        FROM weekly_activity WHERE generation = (
            SELECT generation FROM weekly_activity ORDER BY recorded_at DESC, generation DESC LIMIT 1
        )
    """)


def vitality(commits, created_at, today, truncated=False):
    """Count distinct UTC days, using creation (never the first page) as day zero."""
    created = utc_time(created_at)
    dates, authors = set(), set()
    for commit in commits:
        when = utc_time(commit["committedDate"])
        if not when or when.date() > today:
            continue
        dates.add(when.date())
        author = ((commit.get("author") or {}).get("user") or {}).get("login")
        if author:
            authors.add(author.lower())

    days = sorted(dates)
    recent = sum((today - day).days < 14 for day in days)
    tier = "unknown"
    if recent >= 3:
        tier = "active"
    elif created and created.date() <= today:
        start = created.date()
        if (today - start).days < 10:
            tier = "new"
        elif sum((day - start).days >= 7 for day in days) >= 2:
            tier = "maintained" if (today - days[-1]).days < 30 else "gone-quiet"
        elif days and not truncated:
            tier = "one-burst"

    return {
        "vitality_tier": tier, "history_truncated": int(truncated),
        "commit_days_total": len(days), "commit_days_14d": recent,
        "commit_days_30d": sum((today - day).days < 30 for day in days),
        "last_commit_date": days[-1].isoformat() if days else None,
        "first_commit_date": days[0].isoformat() if days else None,
        "author_count": len(authors),
    }


TEST_PATH = re.compile(
    r"(?:^|/)(?:tests?|evals?|__tests__|spec|e2e)/|(?:^|/)(?:test_[^/]*\.py|evals\.json)$"
    r"|(?:_test|\.test|\.spec)\.[^/]+$", re.I)
SCRIPT_PATH = re.compile(r"\.(?:py|sh|js|ts|mjs|ps1|rb|go|rs)$", re.I)


def tree_cached(row, pushed_at):
    return bool(pushed_at and row.get("tree_pushed_at") == pushed_at and row.get("tree_error") is None)


def tree_stats(tree):
    if type(tree["truncated"]) is not bool or not isinstance(tree["tree"], list):
        raise ValueError("incomplete tree")
    paths = [item["path"].lower() for item in tree["tree"] if item["type"] == "blob"]
    return paths, {
        "tree_truncated": int(tree["truncated"]),
        "test_count": sum(bool(TEST_PATH.search(path)) for path in paths),
        "script_count": sum(bool(SCRIPT_PATH.search(path)) for path in paths),
        "skill_count": sum(path.split("/")[-1] == "skill.md" for path in paths),
        "plugin_manifest_count": sum(path.split("/")[-1] in ("plugin.json", "plugin.yaml", "plugin.yml")
                                     for path in paths),
    }


def link_count(endpoint, status, link, body):
    if (endpoint, status) in (("commits", 409), ("contributors", 204)):
        return 0
    if status != 200:
        return None
    if link is None:
        return len(body) if isinstance(body, list) and len(body) <= 1 else None
    match = re.search(r'<([^>]+)>;\s*rel="last"', link)
    if not match:
        return None
    try:
        page = int(parse_qs(urlsplit(match[1]).query)["page"][0])
        return page if 0 < page < 2**63 else None
    except (KeyError, ValueError):
        return None


def credibility(row, today):
    """A young owner is under 30 days old. Flag over 100 stars per commit."""
    keys = ("stars", "is_archived", "is_fork", "has_license", "test_count", "tree_truncated")
    if row.get("overview_error") or any(row.get(k) is None for k in keys):
        return None, 0.0
    if row.get("vitality_error") and not row.get("vitality_tier"):
        return None, 0.0

    stars, commits = row["stars"], row.get("commit_count")
    no_tests = not row["tree_truncated"] and row["test_count"] == 0
    extreme = (stars > 1000 and commits is not None and commits <= 5 and no_tests
               and row.get("vitality_tier") not in (None, "new"))
    penalty = 25.0 if extreme else 0.0
    owner = utc_time(row.get("owner_created_at"))
    if commits is None or owner is None or row["tree_truncated"]:
        return None, penalty
    evidence = {
        "no_license": not row["has_license"], "no_tests_detected": no_tests,
        "is_fork": row["is_fork"], "archived": row["is_archived"],
        "new_owner_account": 0 <= (today - owner.date()).days < 30,
        "high_star_commit_ratio": stars > 100 * max(1, commits),
    }
    return json.dumps([flag for flag, present in evidence.items() if present]), penalty


def normalize_text(text):
    return " ".join((text or "").split())[:2000]


def readme_pitch(text):
    text = re.sub(r"<!--.*?(?:-->|\Z)", "", text, flags=re.S)
    text = re.sub(r"!\[[^\]\n]*\](?:\([^)\n]*\)|\[[^\]\n]*\])", "", text)
    text = re.sub(r"\[([^\]\n]*)\](?:\([^)\n]*\)|\[[^\]\n]*\])", r"\1", text)
    text = re.sub(r"<[^>\n]+>", "", text)
    lines = []
    for line in text.splitlines():
        line = line.strip(" #>*\t")
        if re.match(r"(?:disclosure|disclaimer|ai disclosure|affiliate disclosure)\b"
                    r"|(?:this (?:project|repo|readme) (?:was |is )?)?(?:built|generated|written) with ai\b"
                    r"|\[[^\]]+\]:\s*https?://|https?://\S*(?:shields.io|badge)", line, re.I):
            continue
        lines.append(line)
    return normalize_text(" ".join(lines))


def pitch_diff(previous, description, readme, pushed_at, now):
    """Keep a fixed baseline across small edits so gradual drift remains visible."""
    return compare_pitch(previous, normalize_text(description), readme_pitch(readme), pushed_at, now)


def compare_pitch(previous, description, pitch, pushed_at, now, *, topics=()):
    """Compare the same normalized excerpts used for practicality evidence."""
    # Version the normalized topic input separately from the two pitch hashes.
    normalized_topics = json.dumps(sorted({topic.lower() for topic in topics}))
    topics_hash = hashlib.sha256(normalized_topics.encode()).hexdigest()
    result = {
        "description_sha256": hashlib.sha256(description.encode()).hexdigest(),
        "readme_pitch_sha256": hashlib.sha256(pitch.encode()).hexdigest(),
        "normalization_version": "1+topics." + topics_hash, "pitch_checked_at": now, "pitch_error": None,
    }
    first = previous.get("baseline_set_at") is None
    if first:
        result["activity_kind"] = "new"
    else:
        desc_ratio = SequenceMatcher(None, previous["baseline_description_text"],
                                     description, autojunk=False).ratio()
        readme_ratio = SequenceMatcher(None, previous["baseline_readme_pitch_text"],
                                       pitch, autojunk=False).ratio()
        similarity = min(desc_ratio, readme_ratio)
        result.update(description_ratio=desc_ratio, readme_ratio=readme_ratio,
                      pitch_similarity=similarity)
        if similarity < 0.955:
            result.update(activity_kind="substantive_update", activity_changed_at=now)
        elif previous.get("pushed_at") != pushed_at:
            result["activity_kind"] = "minor_or_code_push"
        else:
            prior = previous.get("activity_kind")
            sticky = prior in ("substantive_update", "minor_or_code_push")
            result["activity_kind"] = prior if sticky else "unchanged"

    if first or "activity_changed_at" in result:
        result.update(baseline_description_text=description, baseline_readme_pitch_text=pitch,
                      baseline_set_at=now)
    return result


def relevance_score(repo, stack):
    """Normalize the three interest terms against the configured maximum."""
    language = (repo.get("language") or "").lower()
    topics = {topic.lower() for topic in repo.get("topics") or []}
    description = (repo.get("description") or "").lower()
    if not (language or topics or description):
        return None
    languages = {k.lower(): v for k, v in stack["languages"].items()}
    frameworks = {k.lower(): v for k, v in stack["frameworks"].items()}
    keywords = {word.lower() for word in stack["ecosystem_keywords"] if word}
    bonus = max(0, stack["topic_bonus"]) if keywords else 0
    ceiling = max([0, *languages.values()]) + max([0, *frameworks.values()]) + bonus
    if not ceiling:
        return 0.0
    score = languages.get(language, 0) + max((frameworks.get(t, 0) for t in topics), default=0)
    if topics & keywords or any(re.search(r"(?<!\w)" + re.escape(k) + r"(?!\w)", description)
                                for k in keywords):
        score += bonus
    return max(0.0, min(100.0, 100 * score / ceiling))


def readiness_score(row):
    if row.get("tree_error") and row.get("test_count") is None:
        return None
    points = {"active": 35, "maintained": 30, "new": 20, "gone-quiet": 10, "one-burst": 8}
    score = points.get(row.get("vitality_tier"))
    if score is None:
        return None
    if (row.get("test_count") or 0) > 0:
        score += 25
    if row.get("has_license") == 1:
        score += 15
    if row.get("is_archived") == 0:
        score += 15
    if row.get("baseline_readme_pitch_text"):
        score += 10
    return max(0.0, min(100.0, score - row.get("star_farm_penalty", 0.0)))


def practicality(paths, topics, description, pitch):
    evidence = "\n".join([*paths, *topics, description or "", pitch or ""]).lower()
    evidence = evidence.replace("windows subsystem for linux", "wsl")

    def has(pattern):
        return bool(re.search(pattern, evidence))

    cross = has(r"\bcross[- ]platform (?:cli|web|command.line)|\bwindows,? (?:macos|linux)")
    wsl_only = has(r"\bon windows[, ]+(?:use|via|requires?|through) wsl\b")
    unsupported = has(r"\b(?:no windows support|windows (?:is )?(?:unsupported|not supported))\b"
                      r"|(?:\bnot|n't|\bnever|\bno)\b[^.\n]{0,45}\b(?:on|for|support\w*|run\w*|work\w*) windows\b")
    windows = not (unsupported or wsl_only) and (cross or has(
        r"\.ps1\b|\bwindows-(?:latest|20\d\d)|\bwindows (?:ci|install|support)"
        r"|\b(?:supports?|on|for) windows\b"))
    if not cross and has(r"\bpackage\.swift\b|\.xcodeproj\b|\b(?:macos|osascript)[- ]only\b"):
        platform = "macos-only"
    elif wsl_only or (not windows and has(r"\b(?:linux[- ]only|systemd|wayland)\b")):
        platform = "linux-or-wsl"
    elif windows:
        platform = "windows-ok"
    else:
        platform = "unknown"

    local = has(r"\b(?:local[- ]only|offline|no[- ]api[- ]key|local fallback)\b")
    if has(r"\b(?:gpio|esp32|pcb|cuda(?: is)?[- ]required|requires? cuda)\b"):
        cost = "hardware"
    elif not local and has(r"\b(?:requires? (?:a |an )?(?:paid|openai|anthropic) api key"
                           r"|(?:paid|openai|anthropic)[- ]api[- ]key (?:is )?required)\b"):
        cost = "paid-api"
    elif has(r"\b(?:requires? (?:a |an )?(?:hosted |saas |cloud )+account"
             r"|(?:hosted |saas |cloud )+account (?:is )?required)\b"):
        cost = "external-service"
    elif local:
        cost = "self-contained"
    else:
        cost = "unknown"
    return platform, cost


OVERVIEW = """createdAt pushedAt stargazerCount isFork isArchived licenseInfo { spdxId }
    defaultBranchRef { name target { oid } } description primaryLanguage { name }
    repositoryTopics(first: 20) { nodes { topic { name } } }"""
BATCH_SIZE = 20


class FetchError(Exception):
    """Only stable local diagnostics may reach the sidecar, never remote text."""

    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


class GraphQL:
    def __init__(self, request):
        self.request = request
        self.failures = 0

    def batch(self, selections, *, can_split=True):
        """Return data or a FetchError per repo. Split a costly query just once."""
        if self.failures >= 3:
            return dict.fromkeys(selections, FetchError("GraphQL circuit open"))
        queries = []
        for i, (name, fields) in enumerate(selections.items()):
            owner, repo = name.split("/")
            queries.append(f"r{i}: repository(owner: {json.dumps(owner)}, name: {json.dumps(repo)})"
                           f" {{ {fields} }}")
        try:
            response = self.request("query { " + " ".join(queries) + " }")
            if not isinstance(response, dict) or not isinstance(response.get("data"), dict):
                raise FetchError("invalid GraphQL response")
        except FetchError as error:
            if can_split and error.status in (502, "timeout") and len(selections) > 1:
                pairs = list(selections.items())
                half = len(pairs) // 2
                left = self.batch(dict(pairs[:half]), can_split=False)
                right = self.batch(dict(pairs[half:]), can_split=False)
                return {**left, **right}
            self.failures += 1
            return dict.fromkeys(selections, error)

        failed = set()
        for error in response.get("errors") or []:
            path = error.get("path") if isinstance(error, dict) else None
            if isinstance(path, list) and path and isinstance(path[0], str):
                failed.add(path[0])
        results = {}
        for i, name in enumerate(selections):
            alias = f"r{i}"
            data = response["data"].get(alias)
            if alias in failed or not isinstance(data, dict):
                data = FetchError("GraphQL repository unavailable")
            results[name] = data
        if all(isinstance(v, FetchError) for v in results.values()):
            self.failures += 1
        else:
            self.failures = 0
        return results

    def histories(self, heads, since, max_pages):
        """Keep each repo pinned to its overview head across all pages."""
        pending = dict.fromkeys(heads)
        commits = {name: [] for name in heads}
        seen = {name: set() for name in heads}
        results = {}
        for page in range(max_pages):
            if not pending:
                break
            selections = {}
            for name, cursor in pending.items():
                after = f", after: {json.dumps(cursor)}" if cursor else ""
                selections[name] = (
                    "defaultBranchRef { target { oid ... on Commit { "
                    f"history(first: 100, since: {json.dumps(since)}{after}) {{ "
                    "nodes { committedDate author { user { login } } } "
                    "pageInfo { hasNextPage endCursor } } } } }"
                )
            for name, data in self.batch(selections).items():
                del pending[name]
                try:
                    if isinstance(data, FetchError):
                        raise data
                    target = data["defaultBranchRef"]["target"]
                    if target["oid"] != heads[name]:
                        raise FetchError("history head changed")
                    history = target["history"]
                    info = history["pageInfo"]
                    more = info["hasNextPage"]
                    nodes = history["nodes"]
                    if not isinstance(nodes, list) or type(more) is not bool:
                        raise FetchError("invalid history page")
                    commits[name].extend(nodes)
                    if more:
                        cursor = info["endCursor"]
                        if not isinstance(cursor, str) or not cursor or cursor in seen[name]:
                            raise FetchError("invalid history cursor")
                        seen[name].add(cursor)
                        if page + 1 < max_pages:
                            pending[name] = cursor
                            continue
                    results[name] = (commits[name], more)
                except FetchError as error:
                    results[name] = error
                except (TypeError, KeyError):
                    results[name] = FetchError("incomplete history")
        return results
