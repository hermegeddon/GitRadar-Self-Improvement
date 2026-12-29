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


def parse_subject_key(value) -> tuple[str, str | None] | None:
    if not isinstance(value, str) or value != value.strip():
        return None
    repo, separator, subdir = value.partition("::")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo) or any(
            part in (".", "..") for part in repo.split("/")):
        return None
    if not separator:
        return repo.lower(), None

    if (not 1 <= len(subdir) <= 160 or len(subdir.lower()) > 160 or not subdir.isprintable()
            or subdir != subdir.strip() or "\\" in subdir or ":" in subdir
            or any(part.lower() in ("", ".", "..", ".git") for part in subdir.split("/"))):
        return None
    return repo.lower(), subdir.lower()


def canonical_subject_key(value) -> str | None:
    parsed = parse_subject_key(value)
    if parsed is None:
        return None
    repo, subdir = parsed
    return f"{repo}::{subdir}" if subdir else repo


def is_subject_key(value) -> bool:
    return parse_subject_key(value) is not None


SCHEMA_VERSION = 3
V2_COLUMNS = {
    "github_repo_id": "INTEGER", "display_name": "TEXT", "fork_count": "INTEGER",
    "description_text": "TEXT", "language": "TEXT", "topics_json": "TEXT",
    "lineage_kind": "TEXT", "canonical_repo": "TEXT", "canonical_display_name": "TEXT",
    "parent_repo": "TEXT", "parent_display_name": "TEXT", "parent_stars": "INTEGER",
    "parent_pushed_at": "TEXT", "parent_is_archived": "INTEGER", "post_fork_commit_days": "INTEGER",
    "lineage_checked_at": "TEXT", "lineage_error": "TEXT",
}
V3_COLUMNS = {
    "rubric_novelty": "INTEGER", "rubric_utility": "INTEGER", "rubric_craft": "INTEGER",
    "rubric_fit": "INTEGER", "rubric_total": "INTEGER", "rubric_reads": "INTEGER",
    "rubric_anchor_drift": "INTEGER", "rubric_pitch_sha256": "TEXT",
    "rubric_checked_at": "TEXT", "rubric_error": "TEXT", "subjects_head_sha": "TEXT",
    "subjects_count": "INTEGER", "subjects_checked_at": "TEXT", "subjects_error": "TEXT",
}
V3_DEFINITIONS = ",\n    ".join(f"{name} {kind}" for name, kind in V3_COLUMNS.items())
V2_DEFINITIONS = ",\n    ".join(f"{name} {kind}" for name, kind in V2_COLUMNS.items())
SCHEMA = f"""
CREATE TABLE IF NOT EXISTS repo_signals (
    repo_norm                   TEXT PRIMARY KEY,
    {V2_DEFINITIONS},
    {V3_DEFINITIONS},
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

CREATE TABLE IF NOT EXISTS repo_subjects (
    subject_key TEXT PRIMARY KEY, repo_norm TEXT NOT NULL, subdir TEXT NOT NULL,
    kind TEXT NOT NULL, name TEXT NOT NULL DEFAULT '', description TEXT NOT NULL DEFAULT '',
    manifest_path TEXT NOT NULL, body_bytes INTEGER NOT NULL DEFAULT 0, head_sha TEXT
);
CREATE INDEX IF NOT EXISTS idx_subject_repo ON repo_subjects(repo_norm);
CREATE TABLE IF NOT EXISTS subject_relations (
    source_key TEXT NOT NULL, target_key TEXT NOT NULL,
    relation_type TEXT NOT NULL CHECK (relation_type IN ('redirects_to', 'substitutes')),
    provenance TEXT NOT NULL, verified INTEGER NOT NULL DEFAULT 0 CHECK (verified IN (0, 1)),
    note TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL,
    PRIMARY KEY (source_key, target_key, relation_type)
);
CREATE INDEX IF NOT EXISTS idx_relation_target ON subject_relations(target_key);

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
    "rubric": "hook doubt saturated execution_doubt " + " ".join(k for k in V3_COLUMNS if k.startswith("rubric_")),
    "subjects": " ".join(k for k in V3_COLUMNS if k.startswith("subjects_")),
    "overview": "pushed_at head_sha default_branch repo_created_at stars is_fork is_archived "
                "has_license license_spdx overview_checked_at overview_error "
                "github_repo_id display_name fork_count description_text language topics_json",
    "lineage": "lineage_kind canonical_repo canonical_display_name parent_repo parent_display_name "
               "parent_stars parent_pushed_at parent_is_archived post_fork_commit_days "
               "lineage_checked_at lineage_error",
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
        if db.execute("PRAGMA user_version").fetchone()[0] not in (0, 1, 2, SCHEMA_VERSION):
            raise ValueError("unsupported signals schema version")
        if db.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
            raise ValueError("signals database requires WAL")
        db.executescript("BEGIN IMMEDIATE;\n" + SCHEMA)
        columns = {row[1] for row in db.execute("PRAGMA table_info(repo_signals)")}
        for name, sql_type in (V2_COLUMNS | V3_COLUMNS).items():
            if name not in columns:
                db.execute(f"ALTER TABLE repo_signals ADD COLUMN {name} {sql_type}")
        for name in ("github_repo_id", "canonical_repo"):
            db.execute(f"CREATE INDEX IF NOT EXISTS idx_{name} ON repo_signals({name}) "
                       f"WHERE {name} IS NOT NULL")
        db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        db.commit()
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
    if (family == "overview" and values.get("github_repo_id") is not None
            and repo_name(values.get("display_name")) == repo and not values.get("overview_error")):
        db.execute("""UPDATE repo_signals SET lineage_kind='renamed_or_transferred',
                      canonical_repo=?, canonical_display_name=?
                      WHERE github_repo_id=? AND repo_norm<>?
                      AND (overview_checked_at IS NULL OR julianday(overview_checked_at) < julianday(?))""",
                   (repo, values["display_name"], values["github_repo_id"], repo, values.get("overview_checked_at")))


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


def _read_rows(db_path, query):
    try:
        path = Path(db_path).resolve()
        if not path.is_file():
            return []
        uri = "file:" + quote(path.as_posix(), safe="/:") + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            db.execute("PRAGMA query_only=ON")
            db.execute("PRAGMA busy_timeout=100")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version not in (1, 2, SCHEMA_VERSION):
                return []
            if version < SCHEMA_VERSION and query == SIGNAL_QUERY:
                existing = {row[1] for row in db.execute("PRAGMA table_info(repo_signals)")}
                projection = []
                for column in SIGNAL_COLUMNS:
                    default = "0.0" if column == "star_farm_penalty" else "NULL"
                    projection.append(column if column in existing else f"{default} AS {column}")
                query = "SELECT repo_norm, " + ", ".join(projection) + " FROM repo_signals"
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute(query)]
    except (OSError, sqlite3.Error):
        return []


def _read_map(db_path, query):
    return {row["repo_norm"]: row for row in _read_rows(db_path, query)}


def read_repo_subjects_map(db_path):
    by_repo, by_key = {}, {}
    for row in _read_rows(db_path, "SELECT * FROM repo_subjects ORDER BY subject_key"):
        by_repo.setdefault(row["repo_norm"], []).append(row)
        by_key[row["subject_key"]] = row
    return by_repo, by_key


def replace_repo_subjects(conn, repo_norm, tree_head_sha, subjects, now):
    if parse_subject_key(repo_norm) != (repo_norm, None) or not repo_norm:
        raise ValueError("expected a canonical repository name")
    rows = {}
    for subject in subjects:
        subdir = subject["subdir"]
        if not isinstance(subdir, str):
            raise ValueError("subject subdir must be a relative path")
        key = canonical_subject_key(f"{repo_norm}::{subdir}")
        if key is None or canonical_subject_key(subject.get("subject_key", key)) != key:
            raise ValueError("subject key must match its repository and path")
        rows.setdefault(key, (key, repo_norm, subdir, subject["kind"], subject.get("name", ""),
                     subject.get("description", ""), subject["manifest_path"],
                     subject.get("body_bytes", 0), tree_head_sha))

    # Keep the caller's transaction open even when replacement is its first write.
    started_transaction = not conn.in_transaction
    if started_transaction:
        conn.execute("BEGIN")
    conn.execute("SAVEPOINT replace_subjects")
    try:
        conn.execute("DELETE FROM repo_subjects WHERE repo_norm=?", (repo_norm,))
        conn.executemany("""INSERT INTO repo_subjects
            (subject_key, repo_norm, subdir, kind, name, description, manifest_path, body_bytes, head_sha)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""", rows.values())
        upsert_family(conn, repo_norm, "subjects", dict(subjects_head_sha=tree_head_sha,
                      subjects_count=len(rows), subjects_checked_at=now, subjects_error=None))
    except Exception:
        if started_transaction:
            conn.rollback()
        else:
            conn.execute("ROLLBACK TO replace_subjects")
            conn.execute("RELEASE replace_subjects")
        raise
    else:
        conn.execute("RELEASE replace_subjects")


def upsert_subject_relation(conn, source_key, target_key, relation_type, *, provenance,
                            verified=0, note="", now=None):
    source, target = canonical_subject_key(source_key), canonical_subject_key(target_key)
    if not source or not target or source == target:
        raise ValueError("expected two distinct subject keys")
    if relation_type not in ("redirects_to", "substitutes") or provenance not in ("human_curated", "detected_pointer"):
        raise ValueError("invalid subject relation type or provenance")
    if provenance == "detected_pointer":
        verified = 0
    conn.execute("""INSERT INTO subject_relations
        (source_key, target_key, relation_type, provenance, verified, note, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(source_key, target_key, relation_type)
        DO UPDATE SET provenance=excluded.provenance, verified=excluded.verified,
                      note=excluded.note, updated_at=excluded.updated_at
        WHERE subject_relations.provenance != 'human_curated' OR excluded.provenance = 'human_curated'
        """, (source, target, relation_type, provenance, verified, note, now or datetime.now(timezone.utc).isoformat()))


def delete_subject_relation(conn, source_key, target_key, relation_type=None, *, provenance=None):
    return conn.execute("""DELETE FROM subject_relations WHERE source_key=? AND target_key=?
                        AND (? IS NULL OR relation_type=?) AND (? IS NULL OR provenance=?)""",
                        (canonical_subject_key(source_key), canonical_subject_key(target_key),
                         relation_type, relation_type, provenance, provenance)).rowcount


def read_subject_relations(db_path):
    return _read_rows(db_path, "SELECT * FROM subject_relations ORDER BY source_key, target_key, relation_type")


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


SIGNAL_COLUMNS = " ".join(FAMILIES.values()).split() + [
    "curated_description_sha256",
    "curated_readme_pitch_sha256", "curated_at",
]
SIGNAL_QUERY = "SELECT repo_norm, " + ", ".join(SIGNAL_COLUMNS) + " FROM repo_signals"


def acknowledge_curation(db, repo_norm, desc_sha256, pitch_sha256, curated_at):
    """Record a verified page in the caller's transaction, independently of enrichment."""
    db.execute("""UPDATE repo_signals SET curated_description_sha256=?,
                  curated_readme_pitch_sha256=?, curated_at=?
                  WHERE repo_norm=? AND description_sha256=? AND readme_pitch_sha256=?""",
               (desc_sha256, pitch_sha256, curated_at, repo_norm, desc_sha256, pitch_sha256))


def classify_library_curation(signal):
    if (not signal or signal.get("overview_error") or signal.get("pitch_error")
            or signal.get("lineage_kind") == "suspected_impersonator" or signal.get("is_archived")):
        return "skip"
    current = signal.get("description_sha256"), signal.get("readme_pitch_sha256")
    if not all(current):
        return "skip"
    changed = signal.get("activity_changed_at")
    curated = signal.get("curated_at")
    if changed is None:
        return "seed" if curated is None else "current"

    # Later code pushes may change activity_kind without advancing this clock.
    if curated is not None:
        change_time, page_time = utc_time(changed), utc_time(curated)
        if not change_time or not page_time or change_time <= page_time:
            return "current"
    previous = signal.get("curated_description_sha256"), signal.get("curated_readme_pitch_sha256")
    if current != previous:
        return "recurate"
    return "ack_equal" if curated is not None else "current"

COLLAPSING_KINDS = {"renamed_or_transferred", "trivial_fork", "shadow_clone"}


def _resolve_lineage_map(rows):
    groups = {}
    for name, row in rows.items():
        if row.get("github_repo_id") is not None:
            groups.setdefault(row["github_repo_id"], []).append(name)

    def priority(name):
        row = rows[name]
        checked = utc_time(row.get("overview_checked_at")) or datetime.min.replace(tzinfo=timezone.utc)
        return not row.get("overview_error"), checked, repo_name(row.get("display_name")) == name

    for siblings in groups.values():
        if len(siblings) < 2:
            continue
        winner = max(sorted(siblings), key=priority)
        display = rows[winner].get("display_name")
        target = repo_name(display) or winner
        if repo_name(display) != target:
            display = rows.get(target, {}).get("display_name") or target
        current = rows.get(target, {})
        if (current.get("lineage_kind") == "renamed_or_transferred"
                and repo_name(current.get("canonical_repo")) in siblings):
            current.update(lineage_kind="canonical", canonical_repo=None, canonical_display_name=None)
        for name in siblings:
            if name != target:
                rows[name].update(lineage_kind="renamed_or_transferred", canonical_repo=target,
                                  canonical_display_name=display)

    # Freeze the graph before resolving any path. Only display replacements have a three-hop limit.
    edges = {name: (row["lineage_kind"], target, row.get("canonical_display_name") or target)
             for name, row in rows.items() if row.get("lineage_kind") in COLLAPSING_KINDS
             and (target := repo_name(row.get("canonical_repo")))}
    quarantined = {name: row for name, row in rows.items() if row.get("lineage_kind") == "suspected_impersonator"}
    terminals = {}
    for start in edges:
        current = start
        path = set()
        while current in edges and current not in terminals:
            if current in path:
                current = None
                break
            path.add(current)
            current = edges[current][1]
        terminal = terminals.get(current, current)
        terminals.update(dict.fromkeys(path, terminal))

        row = rows[start]
        if terminal is None:
            row.update(lineage_kind="canonical", canonical_repo=None, canonical_display_name=None)
            continue
        if terminal in quarantined:
            row.update(lineage_kind="suspected_impersonator", canonical_repo=None, canonical_display_name=None)
            for key, value in quarantined[terminal].items():
                if key.startswith("parent_") and row.get(key) is None:
                    row[key] = value
            continue

        current = start
        kind = row["lineage_kind"]
        for _ in range(3):
            if current not in edges:
                break
            edge_kind, current, display = edges[current]
            if kind == "renamed_or_transferred" and edge_kind != "renamed_or_transferred":
                kind = edge_kind
        row.update(lineage_kind=kind, canonical_repo=current, canonical_display_name=display)
    return rows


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
    return _resolve_lineage_map(_with_age(_read_map(db_path, SIGNAL_QUERY), stale_after_days, as_of))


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


def alias_map(signal_map):
    """Follow only genuine renames, including chains beyond the display hop limit."""
    edges = {name: target for name, row in signal_map.items()
             if row.get("lineage_kind") == "renamed_or_transferred"
             and (target := repo_name(row.get("canonical_repo")))}
    resolved = {}
    for name in edges:
        current, path = name, set()
        while current in edges and current not in resolved and current not in path:
            path.add(current)
            current = edges[current]
        end = None if current in path else resolved.get(current, current)
        resolved.update(dict.fromkeys(path, end))
    return {key: value for key, value in resolved.items() if value}


def open_watches(marks, aliases):
    """A verdict or known mark on any previous name settles the whole family."""
    def canonical(key):
        repo, separator, path = key.partition("::")
        parent = aliases.get(repo, repo)
        return canonical_subject_key(parent + separator + path) if path else repo_name(parent)

    settled = {canonical(key) for key, row in marks.items()
               if row.get("verdict") is not None or row.get("known")}
    watches = {}
    # The current name takes priority over inherited watches, then the first alias.
    for key in sorted(marks, key=lambda k: (k.partition("::")[0] in aliases, k)):
        name = canonical(key)
        if name and name not in settled and marks[key].get("deferral"):
            watches.setdefault(name, marks[key]["deferral"])
    return watches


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


GENERIC_REPO_NAMES = set("""
skills agent agents mcp cli app web docs tools prompts dotfiles core sdk bot api server client plugin
plugins framework library demo example examples template starter awesome config utils common shared
studio ui chat voice memory search index notes wiki dashboard monitor proxy router gateway runner worker
scheduler pipeline cli-tool ai llm rag eval evals test tests scripts
""".split())
STOPWORDS = GENERIC_REPO_NAMES | set("""
and for the from with that this your you are into using built build based easy simple fast powerful
open source free project tool code github like new use all can its more other self hosted support
""".split())
ATTRIBUTION = re.compile(
    r"\b(fork of|forked from|mirror of|cloned from|adapted from|based on)\s+"
    r"[\x60\[]?(?:https?://github\.com/)?([\w-]+/[\w.-]+)", re.I)
CLONE_TEMPLATE = re.compile(r"\badapted from a trending project\b", re.I)


def post_create_commit_days(commits, created_at, today):
    created = utc_time(created_at)
    if not created:
        return 0
    return len({when.date() for commit in commits if (when := utc_time(commit.get("committedDate")))
                and created.date() < when.date() <= today})


def is_bot_lure(row, today):
    owner = utc_time(row.get("owner_created_at"))
    return (not row.get("is_fork") and not row.get("tree_truncated")
            and owner is not None and 0 <= (today - owner.date()).days < 30
            and row.get("owner_followers") is not None and row["owner_followers"] < 5
            and row.get("fork_count") == 0
            and row.get("commit_count") is not None and row["commit_count"] <= 15
            and (row.get("stars") or 0) >= 50)


def searchable_basename(name):
    owner, basename = name.split("/")
    return len(basename) >= 4 and basename not in GENERIC_REPO_NAMES and owner != basename


def attributions(name, description, pitch):
    text = f"{description or ''}\n{(pitch or '')[:400]}"
    for match in ATTRIBUTION.finditer(text):
        if re.search(r"\b(?:not|never|no\s+longer|neither|nor|isn['\u2019]t|aren['\u2019]t|wasn['\u2019]t)"
                     r"\s+(?:a\s+|an\s+|the\s+)?$", text[:match.start()], re.I):
            continue
        phrase, value = match.groups()
        target = repo_name(value.rstrip("."))
        if not target or target == name:
            continue
        if phrase.lower() in ("adapted from", "based on") and target.split("/")[1] != name.split("/")[1]:
            continue
        yield target


def topics_list(raw):
    try:
        topics = json.loads(raw) if isinstance(raw, str) else raw
    except (ValueError, RecursionError):
        return []
    return [t for t in topics if isinstance(t, str)] if isinstance(topics, list) else []


def upstream_fields(data):
    """Normalize a GraphQL reference for comparison with stored overviews."""
    if not isinstance(data, dict) or not repo_name(data.get("nameWithOwner")):
        return None
    if (type(data.get("stargazerCount", 0)) is not int
            or type(data.get("isArchived", False)) is not bool
            or not isinstance(data.get("description") or "", str)):
        return None
    branch = data.get("defaultBranchRef") or {}
    try:
        language = (data.get("primaryLanguage") or {}).get("name")
        if language is not None and not isinstance(language, str):
            return None
        topics = [node["topic"]["name"] for node in (data.get("repositoryTopics") or {}).get("nodes", [])]
        return {
            "display_name": data["nameWithOwner"], "github_repo_id": data.get("databaseId"),
            "repo_created_at": data.get("createdAt"), "pushed_at": data.get("pushedAt"),
            "stars": data.get("stargazerCount") or 0, "is_archived": data.get("isArchived", False),
            "head_sha": (branch.get("target") or {}).get("oid"),
            "description_text": data.get("description"), "topics_json": json.dumps(topics),
            "language": language,
        }
    except (KeyError, TypeError, AttributeError):
        return None


def _domain_tokens(row, basename):
    text = " ".join([row.get("description_text") or "", *topics_list(row.get("topics_json"))])
    return set(re.findall(r"[a-z0-9]{3,}", text.lower())) - STOPWORDS - set(re.findall(r"\w+", basename))


def _affinity(row, upstream, basename):
    if row.get("head_sha") and row["head_sha"] == upstream.get("head_sha"):
        return True
    desc = normalize_text(row.get("description_text")).lower()
    other = normalize_text(upstream.get("description_text")).lower()
    if desc and other and SequenceMatcher(None, desc, other, autojunk=False).ratio() >= 0.45:
        return True
    language = row.get("language")
    if language is not None and (not language or language.lower() != (upstream.get("language") or "").lower()):
        return False
    shared = _domain_tokens(row, basename) & _domain_tokens(upstream, basename)
    compound = len(basename) >= 8 or "-" in basename or any(c.isdigit() for c in basename)
    return len(shared) >= (1 if compound else 2)


def _matched_upstream(name, row, candidates, pitch, template):
    eligible = {}
    if isinstance(candidates, dict):
        candidates = candidates.values()
    for candidate in candidates:
        if "nameWithOwner" in candidate:
            candidate = upstream_fields(candidate)
        if not candidate or candidate.get("overview_error"):
            continue
        norm = repo_name(candidate.get("display_name") or candidate.get("repo_norm"))
        if not norm or norm == name:
            continue
        if row.get("github_repo_id") is not None and row["github_repo_id"] == candidate.get("github_repo_id"):
            continue
        eligible[norm] = candidate

    for target in attributions(name, row.get("description_text"), pitch):
        if target in eligible:
            return eligible[target]
    created = utc_time(row.get("repo_created_at"))
    if not created or not searchable_basename(name):
        return None
    basename = name.split("/")[1]
    threshold = max(500, 10 * max(1, row.get("stars") or 0))
    def dominance(key):
        return -(eligible[key].get("stars") or 0), key

    for norm in sorted(eligible, key=dominance):
        candidate = eligible[norm]
        older = utc_time(candidate.get("repo_created_at"))
        if (norm.split("/")[1] == basename and (candidate.get("stars") or 0) >= threshold
                and older and (created - older).days >= 30 and (template or _affinity(row, candidate, basename))):
            return candidate
    return None


def _lineage(kind, parent=None):
    # A successful refresh must also clear obsolete parent and canonical metadata.
    parent = parent or {}
    display = parent.get("display_name") or parent.get("repo_norm")
    name = repo_name(display)
    collapse = kind in COLLAPSING_KINDS
    return {
        "lineage_kind": kind, "canonical_repo": name if collapse else None,
        "canonical_display_name": display if collapse else None,
        "parent_repo": name, "parent_display_name": display, "parent_stars": parent.get("stars"),
        "parent_pushed_at": parent.get("pushed_at"),
        "parent_is_archived": int(bool(parent.get("is_archived"))) if name else None,
    }


def classify_lineage(repo_norm, row, raw_overview, upstream_candidates, pitch_text, today):
    display = row.get("display_name") or raw_overview.get("nameWithOwner")
    actual = repo_name(display)
    if actual and actual != repo_norm:
        return dict(_lineage("renamed_or_transferred"), canonical_repo=actual, canonical_display_name=display)

    stars = row.get("stars") or 0
    days = row.get("post_fork_commit_days") or 0
    maintained = row.get("vitality_tier") in ("active", "maintained")
    independent = days >= 5 and maintained
    distributed = (row.get("fork_count") or 0) >= 3 or stars >= 100
    head = row.get("head_sha")
    if row.get("is_fork"):
        raw_parent = raw_overview.get("parent")
        parent = upstream_fields(raw_parent)
        if not parent:
            return _lineage("canonical")
        ancestor = upstream_fields(raw_parent.get("parent"))
        target = parent
        if ancestor and (parent["is_archived"] or ancestor["stars"] > parent["stars"]):
            target = ancestor

        last, pushed = utc_time(row.get("last_commit_date")), utc_time(target["pushed_at"])
        quiet = last and pushed and (last.date() - pushed.date()).days >= 180
        revival = (target["is_archived"] or quiet) and days >= 2 and maintained
        peer = stars >= max(50, 0.5 * max(1, target["stars"])) and days >= 2
        distinct = repo_norm.split("/")[1] != repo_name(target["display_name"]).split("/")[1]
        diverged = head and head not in (parent["head_sha"], target["head_sha"])
        if not row.get("is_archived") and diverged and (revival or peer or independent and (distributed or distinct)):
            return _lineage("meaningful_fork", target)
        return _lineage("trivial_fork", target)

    template = CLONE_TEMPLATE.search(f"{row.get('description_text') or ''}\n{pitch_text or ''}")
    upstream = _matched_upstream(repo_norm, row, upstream_candidates, pitch_text, template)
    few_commits = row.get("commit_count") is not None and row["commit_count"] <= 30
    suspicious = template or (not row.get("fork_count") and stars >= 50 and few_commits)
    if is_bot_lure(row, today) or upstream and suspicious:
        return _lineage("suspected_impersonator", upstream)
    if not upstream:
        return _lineage("canonical")
    if not row.get("is_archived") and head and head != upstream.get("head_sha") and independent and distributed:
        return _lineage("meaningful_fork", upstream)
    return _lineage("shadow_clone", upstream)


def credibility(row, today):
    """A young owner is under 30 days old. Flag over 100 stars per commit."""
    suspect = row.get("lineage_kind") == "suspected_impersonator" or is_bot_lure(row, today)
    partial = json.dumps(["suspected_impersonator"]) if suspect else None
    keys = ("stars", "is_archived", "is_fork", "has_license", "test_count", "tree_truncated")
    if row.get("overview_error") or any(row.get(k) is None for k in keys):
        return partial, 0.0
    if row.get("vitality_error") and not row.get("vitality_tier"):
        return partial, 0.0

    stars, commits = row["stars"], row.get("commit_count")
    no_tests = not row["tree_truncated"] and row["test_count"] == 0
    extreme = (stars > 1000 and commits is not None and commits <= 5 and no_tests
               and row.get("vitality_tier") not in (None, "new"))
    penalty = 25.0 if extreme else 0.0
    owner = utc_time(row.get("owner_created_at"))
    if commits is None or owner is None or row["tree_truncated"]:
        return partial, penalty
    evidence = {
        "no_license": not row["has_license"], "no_tests_detected": no_tests,
        "is_fork": row["is_fork"], "archived": row["is_archived"],
        "new_owner_account": 0 <= (today - owner.date()).days < 30,
        "high_star_commit_ratio": stars > 100 * max(1, commits),
        "suspected_impersonator": suspect,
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


PARENT_REF = """databaseId nameWithOwner createdAt pushedAt stargazerCount forkCount isArchived
    defaultBranchRef { name target { oid } }"""
UPSTREAM_REF = """databaseId nameWithOwner createdAt pushedAt stargazerCount forkCount isArchived
    description primaryLanguage { name } repositoryTopics(first: 10) { nodes { topic { name } } }
    defaultBranchRef { target { oid } }"""
OVERVIEW = """databaseId nameWithOwner forkCount parent { %s parent { %s } }
    createdAt pushedAt stargazerCount isFork isArchived licenseInfo { spdxId }
    defaultBranchRef { name target { oid } } description primaryLanguage { name }
    repositoryTopics(first: 20) { nodes { topic { name } } }""" % (PARENT_REF, PARENT_REF)
BATCH_SIZE = 20
SEARCH_BATCH_SIZE = 4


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
        """Return data or a FetchError per repo."""
        queries = []
        for name, fields in selections.items():
            owner, repo = name.split("/")
            body = f"repository(owner: {json.dumps(owner)}, name: {json.dumps(repo)}) {{ {fields} }}"
            queries.append((name, body))
        return self._aliases(queries, "r", can_split=can_split)

    def upstream_searches(self, basenames):
        names = list(dict.fromkeys(basenames))
        results = {}
        for start in range(0, len(names), SEARCH_BATCH_SIZE):
            queries = []
            for name in names[start:start + SEARCH_BATCH_SIZE]:
                query = json.dumps(f"{name} in:name fork:false stars:>=500")
                body = (f"search(query: {query}, type: REPOSITORY, first: 5) "
                        f"{{ nodes {{ ... on Repository {{ {UPSTREAM_REF} }} }} }}")
                queries.append((name, body))
            for name, result in self._aliases(queries, "s", can_split=True).items():
                if isinstance(result, FetchError):
                    results[name] = result
                elif not isinstance(result.get("nodes"), list):
                    results[name] = FetchError("invalid upstream search")
                else:
                    results[name] = [node for node in result["nodes"] if isinstance(node, dict)
                                     and (norm := repo_name(node.get("nameWithOwner")))
                                     and norm.split("/")[1] == name]
        return results

    def _aliases(self, selections, prefix, *, can_split):
        names = [name for name, _ in selections]
        if self.failures >= 3:
            return dict.fromkeys(names, FetchError("GraphQL circuit open"))
        # Each half has its own response namespace, starting at alias zero.
        queries = [f"{prefix}{i}: {body}" for i, (_, body) in enumerate(selections)]
        try:
            response = self.request("query { " + " ".join(queries) + " }")
            if not isinstance(response, dict) or not isinstance(response.get("data"), dict):
                raise FetchError("invalid GraphQL response")
        except FetchError as error:
            if can_split and error.status in (502, 503, 504, "timeout") and len(selections) > 1:
                half = len(selections) // 2
                left = self._aliases(selections[:half], prefix, can_split=True)
                right = self._aliases(selections[half:], prefix, can_split=True)
                return {**left, **right}
            self.failures += 1
            return dict.fromkeys(names, error)

        errors = {}
        unscoped_error = False
        for error in response.get("errors") or []:
            path = error.get("path") if isinstance(error, dict) else None
            if isinstance(path, list) and path and isinstance(path[0], str):
                errors.setdefault(path[0], []).append(error.get("type"))
            else:
                unscoped_error = True
        results = {}
        for i, name in enumerate(names):
            alias = f"{prefix}{i}"
            data = response["data"].get(alias)
            if alias in errors or not isinstance(data, dict):
                # A missing response key or a transient field error is not a deleted repository.
                null_node = alias in response["data"] and data is None
                missing = (prefix == "r" and not unscoped_error and (alias in errors or null_node)
                           and all(kind == "NOT_FOUND" for kind in errors.get(alias, [])))
                data = FetchError("GraphQL repository unavailable", status="not_found" if missing else None)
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
