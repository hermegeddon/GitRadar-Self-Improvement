"""Find local repository evidence and publish a path-free snapshot."""

import json
import os
import re
import stat
import sys
import tempfile
from collections import defaultdict, deque
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit


SCHEMA = 1
_FILE_LIMIT = 2 * 1024 * 1024
_WSL_MOUNTS = Path("/mnt")
_STAT_KEYS = ("roots_scanned", "roots_skipped", "installed", "cloned", "overlaps")
_STATUSES = ("cloned", "installed")
_SOURCE_KINDS = (
    "directory_name", "external_manifest", "skills_manager", "plugin_manifest", "git_remote",
)
_PRUNED_DIRS = {
    ".git", "node_modules", ".venv", "venv", "__pycache__", ".tox", "target", "dist", "build",
}
_INSTALL_CONTAINERS = {"skills", "plugins"}
_GENERIC_NAMES = {
    "skills", "plugins", "docs", "cli", "tools", "scripts", "app", "core", "src", "lib",
    "test", "tests", "main", "data", "config", "web", "server", "client", "agent", "agents",
}
_OWNER = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_REPO = re.compile(r"[a-z0-9_.-]{1,100}")
_SCP_REMOTE = re.compile(r"(?:([^@/:\\\s]+)@)?([a-z0-9_.-]+):([^/\\].*)", re.IGNORECASE)
_SSH_HOST = re.compile(r"[a-z0-9_.-]+")
_GITHUB_ACCOUNT_ALIAS = re.compile(r"(?:github\.com-[a-z0-9-]+|[a-z0-9-]+-github\.com)")
_WINDOWS_DRIVE = re.compile(r"([a-zA-Z]):[/\\]")
_REMOTE_SECTION = re.compile(r'remote\s+"(origin|upstream)"', re.IGNORECASE)
_GIT_SECTION = re.compile(r"\[([^\]]+)\]\s*(?:[#;].*)?")
_GIT_URL = re.compile(r'url\s*=\s*(?:"([^"\\]*)"|([^"#;\s]+))\s*(?:[#;].*)?', re.IGNORECASE)
_PLUGIN_REPO_FIELDS = {("source",), ("url",), ("repo",), ("repository",), ("repository", "url")}
_LOCK_REPO_FIELDS = _PLUGIN_REPO_FIELDS | {("source", "repo"), ("source", "url")}
_UNRELATED_METADATA = {
    "dependencies", "devDependencies", "peerDependencies", "requires", "author", "homepage", "docs",
}
_YAML_FIELD = re.compile(r"""("[^"]*"|'[^']*'|[\w.-]+)\s*:(?:[ \t]+(.*)|$)""")
_YAML_SCALAR = re.compile(r'''"([^"\\]*)"|'([^']*)'|([^"'\s#]+)''')


def _repo_identity(value):
    if not isinstance(value, str) or not value.isascii():
        return None
    owner, _, repo = value.lower().partition("/")
    if len(owner) > 39 or not _OWNER.fullmatch(owner):
        return None
    if not _REPO.fullmatch(repo) or repo in (".", "..") or repo.endswith(".git"):
        return None
    return f"{owner}/{repo}"


def _overlap_name(value):
    if not isinstance(value, str) or not value.isascii():
        return None
    name = value.lower()
    if len(name) >= 4 and _REPO.fullmatch(name) and name not in _GENERIC_NAMES:
        return name
    return None


def normalize_github_repo_url(raw_url):
    """Return an exact GitHub identity or a name inferred from an SSH alias."""
    if not isinstance(raw_url, str):
        return None
    url = raw_url.strip()
    if any(ord(char) < 32 for char in url):
        return None

    scp = _SCP_REMOTE.fullmatch(url)
    if scp:
        user, host, repo_path = scp.groups()
        if user is None and len(host) == 1 and host.isalpha():
            return None  # A Windows drive-relative path has the same spelling.
        is_ssh = True
    else:
        try:
            parsed = urlsplit(url)
            host = parsed.hostname
            port = parsed.port
        except ValueError:
            return None
        if parsed.scheme not in ("https", "ssh") or not host or parsed.query or parsed.fragment or port == 0:
            return None
        repo_path = parsed.path.removeprefix("/")
        is_ssh = parsed.scheme == "ssh"

    host = host.lower()
    if not repo_path.isascii():
        return None
    repo = _repo_identity(repo_path.lower().removesuffix("/").removesuffix(".git"))
    if repo is None:
        return None
    if host == "github.com" or (is_ssh and host == "ssh.github.com"):
        return {"repo_norm": repo, "exact": True}
    account_alias = host != "not-github.com" and _GITHUB_ACCOUNT_ALIAS.fullmatch(host)
    if is_ssh and _SSH_HOST.fullmatch(host) and ("github.com" not in host or account_alias):
        return {"repo_norm": None, "bare_name": repo.split("/")[1], "exact": False}
    return None


def _file_info(path):
    try:
        return path.lstat()
    except (OSError, ValueError):
        return None


def _is_link(info):
    # Windows directory junctions can look like directories to os.walk.
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _read_text(path, *, limit=_FILE_LIMIT):
    info = _file_info(path)
    if info is None or not stat.S_ISREG(info.st_mode) or _is_link(info):
        return None
    if limit is not None and info.st_size > limit:
        return None
    try:
        with path.open("rb") as handle:
            data = handle.read() if limit is None else handle.read(limit + 1)
        if limit is None or len(data) <= limit:
            return data.decode("utf-8-sig")
    except (OSError, UnicodeError):
        pass
    return None


def _git_path(parent, value):
    drive = _WINDOWS_DRIVE.match(value)
    if drive and sys.platform.startswith("linux"):
        translated = _WSL_MOUNTS / drive[1].lower() / value[3:].replace("\\", "/").lstrip("/")
        if _file_info(translated) is not None:
            return translated
        return None
    return parent / value.replace("\\", "/")


def _git_config(directory, marker):
    git_dir = directory / ".git"
    if stat.S_ISREG(marker.st_mode):
        text = _read_text(git_dir)
        if not text or not text.strip().startswith("gitdir:"):
            return None
        target = text.strip().removeprefix("gitdir:").strip()
        if not target or "\n" in target or "\x00" in target:
            return None
        git_dir = _git_path(directory, target)
        if git_dir is None:
            return None

    common_file = git_dir / "commondir"
    if _file_info(common_file) is not None:
        common = _read_text(common_file)
        if not common or not common.strip() or "\n" in common.strip() or "\x00" in common:
            return None
        git_dir = _git_path(git_dir, common.strip())
        if git_dir is None:
            return None
    return git_dir / "config"


def _remote_urls(text):
    in_remote = False
    continued = False
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not continued and line.startswith(("#", ";")):
            continue
        # Ignore continued values as a unit. Their contents are not section headers.
        in_continuation = continued
        trailing_slashes = len(line) - len(line.rstrip("\\"))
        continued = trailing_slashes % 2 == 1
        if in_continuation or continued:
            continue
        if line.startswith("["):
            section = _GIT_SECTION.fullmatch(line)
            remote = _REMOTE_SECTION.fullmatch(section[1].strip()) if section else None
            in_remote = bool(remote and remote[1] in ("origin", "upstream"))
        elif in_remote:
            match = _GIT_URL.fullmatch(line)
            if match:
                yield match[1] or match[2]


def _json_document(text):
    try:
        return json.loads(text)
    except (ValueError, RecursionError, TypeError):
        return None


def _json_metadata_fields(document, *, skill_lock):
    if not isinstance(document, dict):
        return
    entries = [document]
    if skill_lock and "skills" in document:
        skills = document["skills"]
        if isinstance(skills, dict):
            entries = [entry for name, entry in skills.items() if name not in _UNRELATED_METADATA]
        elif isinstance(skills, list):
            entries = skills
        else:
            return

    paths = sorted(_LOCK_REPO_FIELDS if skill_lock else _PLUGIN_REPO_FIELDS)
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        for path in paths:
            parent = entry if len(path) == 1 else entry.get(path[0])
            if isinstance(parent, dict) and isinstance(value := parent.get(path[-1]), str):
                yield path[-1], value


def _yaml_mapping_fields(text):
    """Read block mapping paths without interpreting YAML tags or scalar content."""
    parents = []
    base_indent = None
    for raw_line in text.splitlines():
        line = raw_line.lstrip(" ")
        if not line.strip() or line.startswith("#"):
            continue
        if line in ("---", "..."):
            if line == "..." or base_indent is not None:
                break
            continue

        indent = len(raw_line) - len(line)
        if base_indent is None:
            base_indent = indent
        is_item = line == "-" or line.startswith("- ")
        while parents and parents[-1][0] >= indent:
            # YAML permits an unindented sequence directly under the skills key.
            if is_item and parents == [(indent, "skills", True)]:
                break
            parents.pop()
        if (not parents and indent != base_indent) or (parents and not parents[-1][2]):
            continue

        if is_item:
            parents.append((indent, None, True))
            value = line[1:].lstrip()
            indent += len(line) - len(value)
            line = value
            if not line or line.startswith("#"):
                continue
        field = _YAML_FIELD.fullmatch(line.rstrip())
        if not field:
            parents.append((indent, None, False))
            continue

        key, value = field.groups()
        key = key.strip("\"'")
        value = (value or "").strip()
        if value.startswith("#"):
            value = ""
        scalar = _YAML_SCALAR.fullmatch(value.split(" #", 1)[0].rstrip())
        scalar_value = next(part for part in scalar.groups() if part is not None) if scalar else None
        path = tuple(parent[1] for parent in parents) + (key,)
        yield path, scalar_value
        parents.append((indent, key, not value))


def _yaml_metadata_fields(text, *, skill_lock):
    allowed = _LOCK_REPO_FIELDS if skill_lock else _PLUGIN_REPO_FIELDS
    root_fields = []
    has_skill_entries = False
    for path, value in _yaml_mapping_fields(text):
        if skill_lock and path[0] == "skills":
            has_skill_entries = True
            if len(path) >= 3 and path[1] not in _UNRELATED_METADATA and path[2:] in allowed and value is not None:
                yield path[-1], value
        elif path in allowed and value is not None:
            root_fields.append((path[-1], value))
    if not has_skill_entries:
        yield from root_fields


def _metadata_identities(path):
    text = _read_text(path)
    if not text:
        return
    skill_lock = path.name == ".skills-manager.lock"
    if path.suffix == ".json" or text.lstrip().startswith(("{", "[")):
        fields = _json_metadata_fields(_json_document(text), skill_lock=skill_lock)
    else:
        fields = _yaml_metadata_fields(text, skill_lock=skill_lock)
    for field, value in fields:
        remote = normalize_github_repo_url(value)
        if remote:
            yield remote
        elif field in ("repo", "repository"):
            repo = _repo_identity(value)
            if repo:
                yield {"repo_norm": repo, "exact": True}


def _directory_evidence(root, kind, max_depth):
    pending = deque([(root, 0, False)])
    visited = set()
    while pending:
        directory, depth, is_entry = pending.popleft()
        name = directory.name
        info = _file_info(directory)
        if info is None:
            continue
        is_container = kind == "installed" and depth == 1 and name.lower() in _INSTALL_CONTAINERS
        if (depth == 0 or is_entry or is_container) and _is_link(info):
            try:
                directory = Path(os.path.realpath(directory, strict=True))
            except (OSError, ValueError):
                continue
            info = _file_info(directory)
        if info is None or _is_link(info) or not stat.S_ISDIR(info.st_mode):
            continue

        identity = (info.st_dev, info.st_ino)
        if identity in visited:
            continue
        marker = _file_info(directory / ".git")
        if marker is not None and (
            _is_link(marker) or not (stat.S_ISDIR(marker.st_mode) or stat.S_ISREG(marker.st_mode))
        ):
            marker = None
        descend = marker is None and depth < max_depth
        if descend or depth == 0:
            try:
                with os.scandir(directory) as entries:
                    if descend:
                        entry_children = kind == "installed" and (depth == 0 or is_container)
                        pending.extend(_child_directories(entries, depth, entry_children))
            except OSError:
                continue
        visited.add(identity)
        yield directory, identity, marker, is_entry, name


def _child_directories(entries, depth, entry_children):
    # A container can share its target with a directory that has weaker traversal rules.
    if depth == 0 and entry_children:
        ordered = sorted(entries, key=lambda item: (item.name.lower() not in _INSTALL_CONTAINERS, item.name))
    else:
        ordered = sorted(entries, key=lambda item: item.name)
    children = []
    for entry in ordered:
        name = entry.name.lower()
        if name in _PRUNED_DIRS:
            continue
        is_entry = entry_children and not (depth == 0 and name in _INSTALL_CONTAINERS)
        if entry_children or entry.is_dir(follow_symlinks=False):
            children.append((Path(entry.path), depth + 1, is_entry))
    return children


def _schema_matches(document):
    return isinstance(document, dict) and type(document.get("schema")) is int and document["schema"] == SCHEMA


def _positive_count(count):
    return type(count) is int and count > 0


def _manifest_repos(path):
    """Read schema-1 snapshots with a repos map keyed by exact owner/repo."""
    document = _json_document(_read_text(Path(path)))
    if not _schema_matches(document) or not isinstance(document.get("repos"), dict):
        return
    for key, row in document["repos"].items():
        repo = _repo_identity(key)
        if not repo or not isinstance(row, dict) or row.get("status") not in _STATUSES:
            continue
        count = row.get("count", 1)
        if _positive_count(count):
            yield repo, row["status"], count


def _evidence_rank(item):
    status, source, _ = item
    return _STATUSES.index(status), _SOURCE_KINDS.index(source)


def _record(records, name, identity, status, source, count=1):
    observation = (status, source, count)
    previous = records[name].get(identity)
    if previous is None or _evidence_rank(observation) > _evidence_rank(previous):
        records[name][identity] = observation


def _summarize(records, *, exact):
    result = {}
    for name, evidence in sorted(records.items()):
        status, source, _ = max(evidence.values(), key=_evidence_rank)
        row = {"source_kind": source, "count": sum(item[2] for item in evidence.values())}
        if exact:
            row["status"] = status
        result[name] = row
    return result


def _scan_root(root, kind, max_depth, exact, overlaps):
    scanned = False
    for directory, identity, marker, is_entry, name in _directory_evidence(root, kind, max_depth):
        scanned = True
        exact_here = set()
        aliases = []
        config = _git_config(directory, marker) if marker is not None else None
        info = _file_info(config) if config is not None else None
        if info is not None:
            # Linked worktrees share one config. Count that checkout family once.
            git_identity = ("git", info.st_dev, info.st_ino)
            for url in _remote_urls(_read_text(config) or ""):
                remote = normalize_github_repo_url(url)
                if remote and remote["exact"]:
                    repo = remote["repo_norm"]
                    exact_here.add(repo)
                    _record(exact, repo, git_identity, kind, "git_remote")
                elif remote:
                    aliases.append((remote["bare_name"], git_identity, "git_remote"))

        has_plugin = False
        for filename, source in (
            ("plugin.yaml", "plugin_manifest"), ("plugin.json", "plugin_manifest"),
            (".skills-manager.lock", "skills_manager"),
        ):
            path = directory / filename
            manifest_info = _file_info(path)
            if manifest_info is None or _is_link(manifest_info) or not stat.S_ISREG(manifest_info.st_mode):
                continue
            has_plugin |= source == "plugin_manifest"
            for remote in _metadata_identities(path):
                repo = remote["repo_norm"]
                if not remote["exact"]:
                    aliases.append((remote["bare_name"], identity, source))
                elif repo not in exact_here:
                    _record(exact, repo, identity, kind, source)
                    exact_here.add(repo)

        if not exact_here and not aliases and (is_entry or has_plugin or marker is not None):
            aliases.append((name, identity, "directory_name"))
        for candidate, evidence_id, source in aliases:
            overlap = _overlap_name(candidate)
            if overlap:
                _record(overlaps, overlap, evidence_id, kind, source)
    return scanned


def _utc(now):
    if now is None:
        return datetime.now(timezone.utc)
    if isinstance(now, (int, float)):
        return datetime.fromtimestamp(now, timezone.utc)
    return now.replace(tzinfo=timezone.utc) if now.tzinfo is None else now.astimezone(timezone.utc)


def scan_local_installs(roots, *, external_manifest_path=None, max_depth=3, now=None):
    """Scan configured {path, kind} roots and return only repository evidence and counts."""
    max_depth = min(3, max(0, max_depth))
    exact = defaultdict(dict)
    overlaps = defaultdict(dict)
    scanned = skipped = 0
    for root in roots:
        if not isinstance(root, dict) or root.get("kind") not in _STATUSES or not root.get("path"):
            skipped += 1
            continue
        try:
            path = Path(root["path"]).expanduser()
        except (TypeError, ValueError, RuntimeError):
            skipped += 1
            continue
        if _scan_root(path, root["kind"], max_depth, exact, overlaps):
            scanned += 1
        else:
            skipped += 1

    if external_manifest_path:
        for repo, status, count in _manifest_repos(external_manifest_path):
            _record(exact, repo, "external", status, "external_manifest", count)
    repos = _summarize(exact, exact=True)
    names = _summarize(overlaps, exact=False)
    return {
        "schema": SCHEMA,
        "generated_at": _utc(now).isoformat(),
        "repos": repos,
        "overlaps": names,
        "stats": {
            "roots_scanned": scanned,
            "roots_skipped": skipped,
            "installed": sum(row["status"] == "installed" for row in repos.values()),
            "cloned": sum(row["status"] == "cloned" for row in repos.values()),
            "overlaps": len(names),
        },
    }


def _validated_rows(rows, *, exact):
    if not isinstance(rows, dict):
        raise ValueError
    result = {}
    normalize = _repo_identity if exact else _overlap_name
    for name, row in rows.items():
        if not isinstance(name, str) or normalize(name) != name or not isinstance(row, dict):
            raise ValueError
        source, count = row.get("source_kind"), row.get("count")
        if source not in _SOURCE_KINDS or not _positive_count(count):
            raise ValueError
        entry = {"source_kind": source, "count": count}
        if exact:
            status = row.get("status")
            if status not in _STATUSES:
                raise ValueError
            entry["status"] = status
        result[name] = entry
    return result


def _cache_snapshot(document):
    if not _schema_matches(document) or not isinstance(document.get("generated_at"), str):
        raise ValueError
    timestamp = datetime.fromisoformat(document["generated_at"])
    if timestamp.tzinfo is None:
        raise ValueError
    stats = document.get("stats", {})
    if not isinstance(stats, dict):
        raise ValueError
    return {
        "schema": SCHEMA,
        "generated_at": _utc(timestamp).isoformat(),
        "repos": _validated_rows(document.get("repos"), exact=True),
        "overlaps": _validated_rows(document.get("overlaps"), exact=False),
        "stats": {key: stats[key] for key in _STAT_KEYS if type(stats.get(key)) is int and stats[key] >= 0},
    }


def write_installs_cache(cache_path, payload):
    """Replace the snapshot atomically using a private temp file beside it."""
    try:
        snapshot = _cache_snapshot(payload)
    except (ValueError, OverflowError):
        raise ValueError("Invalid local installs snapshot.") from None
    cache_path = Path(cache_path)
    temp_path = None
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="\n", dir=cache_path.parent, delete=False
        ) as handle:
            temp_path = Path(handle.name)
            if os.name == "posix":
                os.fchmod(handle.fileno(), 0o600)
            json.dump(snapshot, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, cache_path)
    except OSError:
        raise OSError("Cannot write the local installs cache.") from None
    finally:
        if temp_path is not None:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass


def read_installs_cache(cache_path, *, ttl_seconds=900, now=None):
    """Load the last valid snapshot and mark its age without rescanning."""
    try:
        cache = _cache_snapshot(_json_document(_read_text(Path(cache_path), limit=None)))
        age = (_utc(now) - datetime.fromisoformat(cache["generated_at"])).total_seconds()
    except (TypeError, ValueError, OverflowError):
        return {"repos": {}, "overlaps": {}, "stale": True, "missing": True}
    return dict(cache, stale=not 0 <= age <= ttl_seconds, missing=False)


def match_repo_install_status(cache, repo_norm):
    """Prefer exact inventory evidence when an overlap shares the same name."""
    repo = _repo_identity(repo_norm)
    if repo:
        exact = cache["repos"].get(repo)
        if exact:
            return {"status": exact["status"], "source_kind": exact["source_kind"]}
        overlap = cache["overlaps"].get(repo.split("/")[1])
        if overlap:
            return {"status": "possible_overlap", "source_kind": overlap["source_kind"]}
    return {"status": None, "source_kind": None}
