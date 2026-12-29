"""Offline discovery and unverified lineage hints from repository manifests."""

import json
import re
from urllib.parse import unquote

if __package__:
    from .gitradar_signals_core import canonical_subject_key, parse_subject_key
else:
    from gitradar_signals_core import canonical_subject_key, parse_subject_key


MAX_SUBJECTS_PER_REPO = 40
MAX_DESCRIPTION_CHARS = 240
MAX_MANIFEST_BYTES = 65536
MAX_RELATIONS_PER_MANIFEST = 20

EXCLUDED = {
    "node_modules", "vendor", "third_party", "fixture", "fixtures", "test", "tests",
    "testdata", "bench", "benchmarks", "__pycache__", ".git",
}
EXAMPLES = {"example", "examples", "deprecated", "archive", "archived", "dist", "build", "localized"}
# Match compound suffixes first. Metadata directories belong to the manifest,
# so two plugins need not compete for the same ".claude-plugin" slug.
MANIFESTS = {
    ".claude-plugin/plugin.json": "plugin",
    ".agents/plugins/marketplace.json": "marketplace",
    "SKILL.md": "skill",
    "plugin.json": "plugin",
    "plugin.yaml": "plugin",
}


def safe_subject_key_from_path(repo_norm, subdir) -> str | None:
    repo = parse_subject_key(repo_norm)
    if not repo or repo[1] is not None or not isinstance(subdir, str):
        return None
    if ":" in subdir or any(part != part.strip() for part in subdir.split("/")):
        return None
    return canonical_subject_key(f"{repo[0]}::{subdir}")


def _rank(stub):
    return stub["penalty"], stub["subdir"], stub["manifest_path"]


def discover_tree_subjects(repo_norm: str, blob_paths: list[str], *,
                           max_subjects: int = MAX_SUBJECTS_PER_REPO) -> list[dict]:
    """Preserve blob spelling for fetching, canonicalize identities for comparison."""
    repo = parse_subject_key(repo_norm)
    if not repo or repo[1] is not None or max_subjects <= 0:
        return []
    repo_norm = repo[0]
    by_slug = {}
    primary_slugs = set()
    has_root = False
    has_visible_child = False
    for path in blob_paths:
        if not isinstance(path, str) or path.startswith("/"):
            continue
        suffix = next((name for name in MANIFESTS if path == name or path.endswith("/" + name)), None)
        if not suffix:
            continue
        if path == suffix:
            has_root = True
            continue

        subdir = path[:-(len(suffix) + 1)]
        key = safe_subject_key_from_path(repo_norm, subdir)
        if not key:
            continue
        dirs = path.lower().split("/")[:-1]
        if EXCLUDED.intersection(dirs):
            continue
        slug = subdir.lower().split("/")[-1]
        example = bool(EXAMPLES.intersection(dirs))
        hidden = any(part.startswith(".") for part in dirs)
        if not example:
            primary_slugs.add(slug)
            if not any(part.startswith(".") for part in subdir.split("/")):
                has_visible_child = True

        stub = dict(subject_key=key, repo_norm=repo_norm, subdir=subdir,
                    kind=MANIFESTS[suffix], manifest_path=path, leaf_slug=slug,
                    penalty=len(path) + 100 * hidden + 200 * example)
        # SKILL.md is more specific than plugin metadata in the same folder
        # and always ranks first there by length.
        if slug not in by_slug or _rank(stub) < _rank(by_slug[slug]):
            by_slug[slug] = stub

    # A lone hidden mirror alongside a root manifest cannot establish a
    # second artifact. A distinct ordinary child can, but root has no :: key.
    if has_root and has_visible_child:
        primary_slugs.add(repo_norm.split("/")[1])
    if len(primary_slugs) < 2:
        return []
    return sorted(by_slug.values(), key=_rank)[:min(max_subjects, MAX_SUBJECTS_PER_REPO)]


def fetch_subject_paths_for_repo(stub_list) -> list[str]:
    """Return the fetch order without performing I/O."""
    return [stub["manifest_path"] for stub in sorted(stub_list, key=_rank)]


def _clean(value, limit):
    if not isinstance(value, str):
        return ""
    plain = re.sub(r"</?[A-Za-z!][^<>]*>", " ", value).replace("<", "").replace(">", "")
    printable = "".join(c if c.isprintable() else " " for c in plain)
    return " ".join(printable.split())[:limit].rstrip()


def _yaml_scalar(value, continuation):
    if re.fullmatch(r"[>|](?:[1-9][-+]?|[-+]?[1-9]?)?(?:\s+#.*)?", value):
        return " ".join(continuation)

    value = " ".join([value, *continuation]).strip()
    if value.startswith('"'):
        quoted = re.match(r'"(?:[^"\\]|\\.)*"', value)
        if not quoted:
            return value[1:]
        try:
            return json.loads(quoted[0])
        except ValueError:
            return quoted[0][1:-1]
    if value.startswith("'"):
        quoted = re.match(r"'(?:[^']|'')*'", value)
        return (quoted[0][1:-1] if quoted else value[1:]).replace("''", "'")
    return re.split(r"(?<!\S)#", value, maxsplit=1)[0].rstrip()


def _yaml_fields(text, *, require_front_matter):
    """Read only top-level display scalars. Never resolve YAML tags or aliases."""
    lines = text.splitlines()
    if lines and lines[0].strip() == "---":
        lines = lines[1:]
    elif require_front_matter:
        return {}
    fields = {}
    for index, line in enumerate(lines):
        if line.rstrip() == "---":
            break
        match = re.fullmatch(r"(name|description):[ \t]*(.*)", line)
        if not match:
            continue
        key, value = match.groups()
        continuation = []
        for pos in range(index + 1, len(lines)):
            part = lines[pos]
            if part and not part[0].isspace():
                break
            continuation.append(part.strip())
        fields[key] = _yaml_scalar(value.strip(), continuation)
    return fields


REDIRECTS = {"moved to", "redirects to", "superseded by", "replaced by", "mirror of"}
SUBSTITUTES = {"copied from", "adapted from", "fork of", "substitute for"}
POINTER = re.compile(
    r"\b(" + "|".join(sorted(REDIRECTS | SUBSTITUTES)) +
    r")\b:?\s+(?:\[[^\]\n]{1,120}\]\()?[\"'`<(*]*(\S+)", re.I)
NEGATED = re.compile(r"\b(?:not|no|never|neither|nor|unlike|without|cannot)\b|n['’]t\b", re.I)
GITHUB_RESERVED = {
    "settings", "sponsors", "orgs", "topics", "marketplace", "issues", "pull", "pulls",
    "gist", "explore", "trending", "search", "login", "about", "security",
}


def _target_key(token):
    wrappers = ",;!?)]>\"'`*"
    token = token.rstrip(wrappers)
    if not token.endswith(".."):
        token = token.removesuffix(".").rstrip(wrappers)
    if any(c in token for c in "<>\"'`"):
        return None
    url = re.fullmatch(r"(?:https?://)?(?:www\.)?(github\.com|skills\.sh)/([^?#]+)(?:[?#].*)?", token, re.I)
    if not url:
        repo, sep, subdir = token.partition("::")
        return safe_subject_key_from_path(repo, subdir) if sep else None

    try:
        parts = [unquote(part, errors="strict") for part in url[2].removesuffix("/").split("/")]
    except UnicodeError:
        return None
    if len(parts) < 2 or any(part in ("", ".", "..") or not part.isprintable()
                             or re.search(r'[\s:/\\<>]', part) for part in parts):
        return None
    repo = parts[0] + "/" + parts[1].removesuffix(".git")
    if url[1].lower() == "skills.sh":
        return safe_subject_key_from_path(repo, parts[2]) if len(parts) == 3 else None
    if parts[0].lower() in GITHUB_RESERVED:
        return None
    if len(parts) == 2:
        return canonical_subject_key(repo)
    if len(parts) < 5 or parts[2] not in ("tree", "blob"):
        return None
    subdir = "/".join(parts[4:])
    if parts[2] == "blob":
        for suffix in MANIFESTS:
            if subdir == suffix:
                return canonical_subject_key(repo)
            if subdir.endswith("/" + suffix):
                subdir = subdir.removesuffix("/" + suffix)
                break
        else:
            return None
    return safe_subject_key_from_path(repo, subdir)


def _relations(source, texts):
    source = canonical_subject_key(source)
    if not source:
        return
    listing_key = f"{source.partition('::')[0]}::{source.rsplit('/', 1)[-1]}"
    seen = set()
    for match in (m for text in texts for m in POINTER.finditer(text)):
        prefix = match.string[max(0, match.start() - 100):match.start()]
        if NEGATED.search(re.split(r"[.!?;]\s|\n\s*\n", prefix)[-1]):
            continue
        target = _target_key(match[2])
        if target == listing_key and "skills.sh/" in match[2].lower():
            continue
        phrase = match[1].lower()
        relation = "redirects_to" if phrase in REDIRECTS else "substitutes"
        if not target or target == source or (target, relation) in seen:
            continue
        seen.add((target, relation))
        yield dict(source_key=source, target_key=target, relation_type=relation,
                   provenance="detected_pointer", verified=0, note=phrase)
        if len(seen) == MAX_RELATIONS_PER_MANIFEST:
            return


def parse_subject_manifest(subject_stub: dict, raw_text: str) -> dict:
    """Return a display row with inert defaults for binary or malformed metadata."""
    if not isinstance(raw_text, str):
        raw_text = ""
    data = raw_text.encode("utf-8", "replace")
    prefix = data[:MAX_MANIFEST_BYTES]
    binary = b"\0" in prefix or re.search(rb"[\x01-\x08\x0e-\x1f]{4}", prefix)
    text = "" if binary else prefix.decode("utf-8-sig", "ignore")
    if subject_stub["manifest_path"].endswith(".json"):
        try:
            fields = json.loads(text)
        except (ValueError, RecursionError):
            fields = {}
        if not isinstance(fields, dict):
            fields = {}
        texts = (value for value in fields.values() if isinstance(value, str))
    else:
        fields = _yaml_fields(text, require_front_matter=subject_stub["manifest_path"].endswith(".md"))
        # A truncated final token could turn a longer target into a different key.
        if len(data) > len(prefix):
            text = re.sub(r"(?<!\S)\S+\Z", "", text)
        texts = [text]

    name = (_clean(fields.get("name"), 120) or _clean(subject_stub["leaf_slug"], 120)
            or _clean(subject_stub["repo_norm"].split("/")[-1], 120))
    return dict(subject_stub, name=name, description=_clean(fields.get("description"), MAX_DESCRIPTION_CHARS),
                body_bytes=len(data), relations=list(_relations(subject_stub["subject_key"], texts)))
