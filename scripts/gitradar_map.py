"""Offline landscape artifacts and standard-library readers for Studio."""
import copy
import hashlib
import heapq
import html
import importlib.util
import inspect
import json
import math
import os
import re
import sqlite3
import struct
import sys
import tempfile
import urllib.request
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
from itertools import chain, combinations
from pathlib import Path

import gitradar_sanity as sanity
from gitradar_decompose import _NoRedirect, _http_host, _scrub_paths, _without_notes, is_loopback_url

MAP_SCHEMA_VERSION = 1
GROUPING_PACKAGES = ("numpy", "scipy", "scikit-learn", "umap-learn", "numba>=0.61")
LEVELS = (8, 16, 32, 64, 128, 256)
NEIGHBOURS = 8
KNN_POOL = 15
DEFAULT_TWIN_THRESHOLD = 0.90
MAX_TWINS = 500
MAX_ANCHORS = 25
CATALOG_STOP_WORDS = frozenset("""
mcp server servers plugin plugins skill skills agent agents claude hermes github tool tools cli
python typescript javascript rust code app library framework api sdk open source built build using
support supports simple fast lightweight modern etc this official collection repo repository
awesome ai powered generated written assistant assistants protocol model context the with for of
and an to in is by from your you based project applications application client packages package
""".split())


class MapError(Exception):
    pass


class MissingPackages(MapError):
    pass


def resolve_map_dir(settings, data_dir):
    return settings.get("map.dir") or os.path.join(data_dir, "map")


def resolve_vectors_db(settings):
    return settings.get("map.vectors_db_path") or settings.get("index.db_path")


def _now():
    return datetime.now(timezone.utc).isoformat()


def _open_db(path):
    if not path or not os.path.isfile(path):
        raise MapError("Missing SQLite index or vector database")
    db = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    return db


def _list(value):
    if isinstance(value, list):
        return value
    try:
        parsed = json.loads(value or "[]")
    except ValueError:
        return (value or "").replace(",", " ").split()
    return parsed if isinstance(parsed, list) else []


_FIELDS = "full_name display_name description topics stars language sources library_pages".split()


def _repos(path):
    if not path or not os.path.isfile(path):
        return {}
    with closing(_open_db(path)) as db:
        columns = {row[1] for row in db.execute("PRAGMA table_info(repos)")}
        if "full_name" not in columns:
            return {}
        fields = ",".join(field for field in _FIELDS if field in columns)
        return {row["full_name"].lower(): dict(row) for row in db.execute(f"SELECT {fields} FROM repos")}


def _meta(db):
    return dict(db.execute("SELECT name, value FROM meta WHERE name LIKE 'embed_%'"))


def _validate(blob, dim):
    if not isinstance(blob, bytes) or len(blob) < 8 or len(blob) % 4 or (dim and len(blob) != dim * 4):
        raise MapError("Invalid or inconsistent vector dimension")
    values = (memoryview(blob).cast("f") if sys.byteorder == "little"
              else struct.unpack(f"<{len(blob) // 4}f", blob))
    if not math.isfinite(sum(values)) or not any(values):
        raise MapError("Non-finite or zero vector")
    return len(values)


def _canonical(key, aliases):
    name = key.lower()
    seen = set()
    while name in aliases and name not in seen:
        seen.add(name)
        name = aliases[name].lower()
    return min(seen) if name in seen else name


def _aliases(signals, aliases=None):
    targets = {name.lower(): row["canonical_repo"].lower() for name, row in (signals or {}).items()
               if row.get("lineage_kind") in sanity.COLLAPSING_KINDS and row.get("canonical_repo")}
    targets.update({key.lower(): value.lower() for key, value in (aliases or {}).items()})
    return {key: _canonical(key, targets) for key in targets}


def _vectors(source, signals_map, *, hash_only=False):
    aliases = _aliases(signals_map)
    chosen = {}
    with closing(_open_db(source)) as db:
        meta = _meta(db)
        try:
            dim = int(meta.get("embed_dim") or 0)
        except ValueError as error:
            raise MapError("Invalid embedding dimension") from error
        total = 0
        for raw, blob in db.execute("SELECT key, vector FROM repo_vectors ORDER BY key"):
            if hash_only:
                if not isinstance(blob, bytes) or len(blob) < 8 or len(blob) % 4:
                    raise MapError("Invalid vector size")
                dim = dim or len(blob) // 4
            else:
                dim = _validate(blob, dim)
            total += 1
            key = raw.lower()
            target = aliases.get(key, key)
            if target not in chosen or target == key:
                chosen[target] = (key, None if hash_only else blob, hashlib.sha256(blob).hexdigest())

    hashes = [(key, chosen[key][2]) for key in sorted(chosen)]
    identity = [meta.get("embed_model", ""), meta.get("embed_revision", ""), dim, hashes]
    fingerprint = hashlib.sha256(json.dumps(identity, separators=(",", ":")).encode()).hexdigest()
    return chosen, meta, dim, total, fingerprint


def _fast_fingerprint(source, signals_map):
    chosen, _, _, _, fingerprint = _vectors(source, signals_map, hash_only=True)
    return fingerprint, len(chosen)


def load_map_corpus(index_db_path, *, vectors_db_path=None, signals_map=None):
    source = vectors_db_path or index_db_path
    repos = _repos(source) if source != index_db_path else {}
    repos.update(_repos(index_db_path))
    chosen, meta, dim, total, fingerprint = _vectors(source, signals_map)

    items, blobs = [], []
    for key, (original, blob, _) in sorted(chosen.items()):
        row = repos.get(key) or repos.get(original, {})
        title = row.get("display_name") if key in repos else key
        items.append(dict(row, full_name=key, display_name=title or key,
                          description=row.get("description") or "", sources=_list(row.get("sources")),
                          library_pages=_list(row.get("library_pages"))))
        blobs.append(blob)
    return dict(items=items, blobs=blobs, dim=dim, meta=meta, fingerprint=fingerprint,
                vectors_source=os.path.basename(source), collapsed_aliases=total - len(items))


def clean_label_text(name, description, topics):
    if isinstance(topics, list):
        topics = " ".join(topics)
    text = html.unescape(f"{name.split('/')[-1]}\n{description}\n{topics or ''}").lower()
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)|https?://\S+|<[^>]*>|\]\([^)]*\)", " ", text)
    text = re.sub(r"\b(?:built|created|generated|written) (?:with|by) "
                  r"(?:ai|claude|gpt-?[\w.-]*|chatgpt|llm|codex|cursor|(?:github\s+)?copilot|gemini|anthropic|openai)\b",
                  " ", text)
    return " ".join(word for word in re.findall(r"[^\W_]{2,}", text)
                    if word not in CATALOG_STOP_WORDS)


def is_socket_endpoint(endpoint):
    return endpoint.startswith("unix://") or (
        endpoint.endswith(".sock") and (endpoint.startswith("/") or os.path.isabs(endpoint)))


def _socket_embedder(path, model, timeout):
    import socket

    if not hasattr(socket, "AF_UNIX"):
        raise MapError("Unix domain sockets are not supported on this platform")
    spec = importlib.util.spec_from_file_location("meaning", Path(__file__).with_name("gitradar-meaning.py"))
    meaning = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(meaning)
    return meaning.Embedder(path, model=model, timeout=timeout), (meaning.MeaningUnavailable, meaning.MeaningStale)


def _post_embeddings(opener, endpoint, model, texts, token, timeout):
    payload = json.dumps({"model": model, "input": texts}).encode()
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(endpoint, data=payload, headers=headers)
    with opener(request, timeout=timeout) as response:
        if getattr(response, "status", 200) != 200:
            raise MapError("Embedding request failed")
        rows = json.load(response)["data"]
    ordered = sorted(enumerate(rows), key=lambda pair: pair[1].get("index", pair[0]))
    if [row.get("index", i) for i, row in ordered] != list(range(len(texts))):
        raise MapError("Invalid embedding response order or count")
    return [row["embedding"] for _, row in ordered]


def _publish_vectors(path, repos, hashes, blobs, meta):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    os.close(fd)
    try:
        with closing(sqlite3.connect(tmp)) as db:
            db.executescript("""
                CREATE TABLE repos(full_name TEXT PRIMARY KEY, display_name, description, topics,
                                   stars INTEGER, language, sources, library_pages);
                CREATE TABLE repo_hashes(key TEXT PRIMARY KEY, hash TEXT);
                CREATE TABLE repo_vectors(key TEXT PRIMARY KEY, vector BLOB);
                CREATE TABLE meta(name TEXT PRIMARY KEY, value TEXT);
            """)
            db.executemany("INSERT INTO repos VALUES (?,?,?,?,?,?,?,?)",
                           ([row.get(field) for field in _FIELDS] for row in repos.values()))
            db.executemany("INSERT INTO repo_hashes VALUES (?,?)", hashes.items())
            db.executemany("INSERT INTO repo_vectors VALUES (?,?)", blobs.items())
            db.executemany("INSERT INTO meta VALUES (?,?)", meta.items())
            db.commit()
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def embed_offline_vectors(index_db_path, vectors_db_path, *, endpoint, model, api_key="", timeout=30,
                          allow_remote=False, force=False, batch_size=32, opener=None, revision=""):
    if not vectors_db_path or not index_db_path or Path(index_db_path).resolve() == Path(vectors_db_path).resolve():
        raise MapError("Choose a separate vector database to preserve the index")
    socket_path = endpoint.removeprefix("unix://")
    socket = is_socket_endpoint(endpoint)
    if not socket and not is_loopback_url(endpoint) and not (allow_remote is True and _http_host(endpoint)):
        raise MapError("Non-loopback embedding endpoint refused")
    if batch_size < 1:
        raise MapError("Invalid embedding batch size")
    if socket:
        embedder, socket_errors = _socket_embedder(socket_path, model, timeout)
    opener = opener or urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect()).open
    repos = _repos(index_db_path)
    if not repos:
        raise MapError("No repositories in the index")
    with closing(_open_db(index_db_path)) as db:
        hashes = {key.lower(): digest for key, digest in db.execute("SELECT key, hash FROM repo_hashes")
                  if key.lower() in repos}
    if hashes.keys() != repos.keys():
        raise MapError("Incomplete index hashes")

    blobs = {}
    dim = 0
    if not force and os.path.isfile(vectors_db_path):
        with closing(_open_db(vectors_db_path)) as db:
            previous = _meta(db)
            if previous.get("embed_model") == model and previous.get("embed_revision") == revision:
                for key, digest, blob in db.execute("SELECT key, hash, vector FROM repo_hashes "
                                                    "JOIN repo_vectors USING(key)"):
                    if key in hashes and hashes[key] == digest:
                        dim = _validate(blob, dim)
                        blobs[key] = blob

    pending = sorted(repos.keys() - blobs.keys())
    for start in range(0, len(pending), batch_size):
        keys = pending[start:start + batch_size]
        texts = ["\n".join(_scrub_paths(_without_notes(repos[key].get(field) or ""))
                           for field in ("full_name", "description", "topics", "language")) for key in keys]
        if socket:
            try:
                vectors = [embedder.encode(text) for text in texts]
            except socket_errors as error:
                raise MapError("Embedding socket failed") from error
        else:
            vectors = _post_embeddings(opener, endpoint, model, texts, api_key, timeout)
        for key, vector in zip(keys, vectors, strict=True):
            if not isinstance(vector, list) or any(type(x) not in (int, float) for x in vector):
                raise MapError("Invalid embedding values")
            blob = struct.pack(f"<{len(vector)}f", *vector)
            dim = _validate(blob, dim)
            blobs[key] = blob

    meta = dict(embed_model=model, embed_revision=revision, embed_dim=dim, embed_count=len(blobs), refreshed_at=_now())
    _publish_vectors(vectors_db_path, repos, hashes, blobs, meta)
    return dict(meta, embedded=len(pending), reused=len(blobs) - len(pending))


def grouping_packages_available():
    return all(importlib.util.find_spec(name) is not None for name in ("numpy", "scipy", "sklearn", "umap"))


def _read_json(path):
    try:
        return json.loads(Path(path).read_bytes())
    except (OSError, ValueError, RecursionError):
        return None


def _write_json(path, doc):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        tmp = Path(stream.name)
    try:
        tmp.write_bytes(json.dumps(doc, separators=(",", ":"), allow_nan=False).encode() + b"\n")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def read_map_artifacts(map_dir):
    files = {}
    for name, kind in (("data", list), ("groups", list), ("meta", dict), ("dreams", dict)):
        value = _read_json(Path(map_dir) / f"map-{name}.json")
        files[name] = value if isinstance(value, kind) else None
    return files


def _floor4(value):
    return math.trunc(float(value) * 10000) / 10000


def _distances(vectors, threshold):
    import numpy as np

    n = len(vectors)
    k = min(KNN_POOL, n - 1)
    indices = np.empty((n, k), dtype=np.int32)
    scores = np.empty((n, k), dtype=np.float32)
    condensed = np.empty(n * (n - 1) // 2, dtype=np.float32)
    twins = []
    offset = 0
    for start in range(0, n, 512):
        block = vectors[start:start + 512] @ vectors.T
        np.clip(block, -1, 1, out=block)
        for i, row in enumerate(block, start):
            row[i] = -np.inf
            best = np.argpartition(row, -k)[-k:]
            indices[i] = best[np.lexsort((best, -row[best]))]
            scores[i] = row[indices[i]]
            upper = row[i + 1:]
            condensed[offset:offset + len(upper)] = upper
            offset += len(upper)
            hits = np.flatnonzero(upper >= threshold)
            if len(hits) > MAX_TWINS:
                hits = hits[np.argpartition(upper[hits], -MAX_TWINS)[-MAX_TWINS:]]
            for j in hits:
                heapq.heappush(twins, (float(upper[j]), i, i + 1 + int(j)))
                if len(twins) > MAX_TWINS:
                    heapq.heappop(twins)

    # Reuse the packed upper triangle. SciPy widens to double for Ward.
    condensed *= -2
    condensed += 2
    np.sqrt(condensed, out=condensed)
    return condensed, indices, scores, [[i, j, _floor4(s)] for s, i, j in sorted(twins, reverse=True)]


def _layout(vectors, indices, scores, seed):
    import numpy as np
    import umap

    n = len(vectors)
    options = dict(n_neighbors=min(15, n - 1), min_dist=0.35, spread=1.4, metric="cosine", random_state=seed)
    if n == 3:
        options["init"] = "random"  # Spectral initialization needs more than three rows.
    if n > 16 and "precomputed_knn" in inspect.signature(umap.UMAP).parameters:
        neighbors = np.column_stack((np.arange(n, dtype=np.int32), indices))
        distances = np.column_stack((np.zeros(n, dtype=np.float32), np.clip(1 - scores, 0, 2)))
        options["precomputed_knn"] = (neighbors, distances)
    xy = umap.UMAP(**options).fit_transform(vectors)
    low, high = np.percentile(xy, [1, 99], axis=0)
    scaled = (xy - low) / np.maximum(high - low, 1e-9)
    return np.clip(scaled * 1.06 - 0.03, -0.03, 1.03).round(4).tolist()


def group_labels(documents):
    import numpy as np
    from sklearn.feature_extraction.text import CountVectorizer, ENGLISH_STOP_WORDS

    vectorizer = CountVectorizer(ngram_range=(1, 2), stop_words=sorted(ENGLISH_STOP_WORDS | CATALOG_STOP_WORDS),
                                 min_df=1, max_features=20000)
    try:
        counts = vectorizer.fit_transform(documents)
    except ValueError as error:
        if "empty vocabulary" in str(error):
            return [[] for _ in documents]
        raise
    terms = vectorizer.get_feature_names_out()
    average = counts.sum() / len(documents)
    idf = np.log1p(average / np.asarray(counts.sum(axis=0)).ravel())
    labels = []
    for row in counts:
        words = []
        for index in np.argsort(-row.data * idf[row.indices], kind="stable"):
            term = terms[row.indices[index]]
            if not any(term in word or word in term for word in words):
                words.append(str(term))
            if len(words) == 4:
                break
        labels.append(words)
    return labels


def _level(points, vectors, documents, ids, count):
    import numpy as np

    groups, texts, centers = [], [], []
    for group_id in np.unique(ids).tolist():
        members = np.flatnonzero(ids == group_id)
        size = len(members)
        rows = vectors[members]
        total = rows.sum(axis=0, dtype=np.float64)
        cohesion = (total @ total - size) / (size * (size - 1)) if size > 1 else 0.0
        central = members[np.argsort(-(rows @ total), kind="stable")[:MAX_ANCHORS]]
        medoid = points[central[0]]
        groups.append(dict(id=group_id, size=size, cohesion=round(float(cohesion), 5),
                           medoid=medoid["n"], at=[medoid["x"], medoid["y"]],
                           anchors=[points[i]["n"] for i in central]))
        texts.append(" ".join(documents[i] for i in members))
        centers.append(total / max(np.linalg.norm(total), 1e-12))

    for group, words in zip(groups, group_labels(texts)):
        group["words"] = words
    for point, group_id in zip(points, ids.tolist()):
        point["g"].append(group_id)
    average = sum(g["size"] * g["cohesion"] for g in groups) / len(points)
    level = dict(count=count, cohesion=round(average, 5), groups=groups)
    if count <= 32:
        level["region_sims"] = {f"{a}:{b}": round(float(centers[a] @ centers[b]), 6)
                                for a, b in combinations(range(len(groups)), 2)}
    return level


def _artifacts_match(map_dir, fingerprint, repo_count, twin_threshold):
    folder = Path(map_dir)
    meta = _read_json(folder / "map-meta.json")
    if (not isinstance(meta, dict) or meta.get("schema_version") != MAP_SCHEMA_VERSION
            or meta.get("fingerprint") != fingerprint or meta.get("twin_threshold") != twin_threshold
            or meta.get("repo_count") != repo_count):
        return False
    groups = _read_json(folder / "map-groups.json")
    if not isinstance(groups, list) or not groups or not all(
            isinstance(level, dict) and level.get("groups") for level in groups):
        return False
    data = _read_json(folder / "map-data.json")
    return isinstance(data, list) and len(data) == repo_count


def build_landscape_map(index_db_path, map_dir, *, vectors_db_path=None, signals_map=None,
                        twin_threshold=DEFAULT_TWIN_THRESHOLD, skip_unchanged=False, seed=6):
    if skip_unchanged:
        fingerprint, repo_count = _fast_fingerprint(vectors_db_path or index_db_path, signals_map)
        if repo_count >= 3 and _artifacts_match(map_dir, fingerprint, repo_count, twin_threshold):
            return dict(skipped=True, fingerprint=fingerprint, repo_count=repo_count, map_dir=str(map_dir))

    corpus = load_map_corpus(index_db_path, vectors_db_path=vectors_db_path, signals_map=signals_map)
    items = corpus["items"]
    result = dict(fingerprint=corpus["fingerprint"], repo_count=len(items), map_dir=str(map_dir))
    if len(items) < 3:
        raise MapError("At least three repositories are required")
    if not grouping_packages_available():
        raise MissingPackages("Map builds need " + ", ".join(GROUPING_PACKAGES))

    import numpy as np
    from scipy.cluster.hierarchy import fcluster, linkage

    vectors = np.vstack([np.frombuffer(blob, dtype="<f4") for blob in corpus.pop("blobs")])
    norms = np.sqrt(np.einsum("ij,ij->i", vectors, vectors, dtype=np.float64))
    vectors /= norms[:, None]
    condensed, indices, scores, twins = _distances(vectors, twin_threshold)
    tree = linkage(condensed, method="ward")
    del condensed
    xy = _layout(vectors, indices, scores, seed)
    points, documents = [], []
    for i, item in enumerate(items):
        neighbors = [[int(j), _floor4(s)] for j, s in zip(indices[i, :NEIGHBOURS], scores[i])]
        points.append(dict(n=item["full_name"], t=item["display_name"], s=item["description"][:240],
                           x=xy[i][0], y=xy[i][1], g=[], nb=neighbors, src=item["sources"]))
        documents.append(clean_label_text(item["full_name"], item["description"], item.get("topics")))
    counts = [level for level in LEVELS if 2 <= level <= len(items)] or [min(8, len(items) - 1)]
    levels = [_level(points, vectors, documents, fcluster(tree, count, criterion="maxclust") - 1, count)
              for count in counts]
    meta = dict(corpus["meta"], schema_version=MAP_SCHEMA_VERSION, generated_at=_now(),
                fingerprint=result["fingerprint"], repo_count=len(items), embed_dim=corpus["dim"],
                vectors_source=corpus["vectors_source"], twin_threshold=twin_threshold, twins=twins,
                stats={"collapsed_aliases": corpus["collapsed_aliases"], "levels": counts})
    for name, value in (("data", points), ("groups", levels), ("meta", meta)):
        _write_json(Path(map_dir) / f"map-{name}.json", value)
    return dict(result, skipped=False)


def match_custom_region_names(levels, saved_records, *, aliases=None):
    levels = copy.deepcopy(levels)
    aliases = _aliases(None, aliases)

    def canonical(name):
        return aliases.get(name.lower(), name.lower())

    matches = []
    for r, record in enumerate(saved_records):
        anchors = set(map(canonical, record["anchor_repos"]))
        if not anchors:
            continue
        medoid = canonical(record.get("medoid_repo") or "")
        words = set(record.get("auto_words", []))
        for level in levels:
            if level["count"] != record["level_count"]:
                continue
            for group in level["groups"]:
                central = set(map(canonical, group["anchors"]))
                central.add(canonical(group["medoid"]))
                members = central.union(map(canonical, group.get("members", [])))
                recall = len(anchors & members) / len(anchors)
                hit = bool(medoid and medoid in central)
                if recall < 0.4 or (len(anchors) <= 4 and (recall < 0.5 or not hit)):
                    continue
                terms = set(group["words"])
                overlap = len(words & terms) / max(1, len(words | terms))
                matches.append((recall + 0.1 * hit + 0.05 * overlap, r, group))

    used = set()
    for _, r, group in sorted(matches, key=lambda match: -match[0]):
        if r in used or "custom_id" in group:
            continue
        record = saved_records[r]
        group.update(custom_name=record["name"], custom_id=record["id"], provenance="human_curated")
        used.add(r)
    return levels


def _edges(points, i):
    for j, score in points[i].get("nb", []):
        if type(j) is int and 0 <= j < len(points) and j != i:
            yield j, score


def top_neighbors_for(keys, map_data, *, signals_map=None, aliases=None, limit=3):
    targets = _aliases(signals_map, aliases)
    evidence = sanity.make_evidence({}, signals_map or {}, aliases)
    names = [p["n"].lower() for p in map_data]
    canonical = [targets.get(name, name) for name in names]
    positions = {name: i for i, name in enumerate(canonical)}
    positions.update({name: i for i, name in enumerate(names)})
    rejected = {canonical[i] for i, name in enumerate(names)
                if evidence.signal(name).get("lineage_kind") == sanity.QUARANTINE}
    result = {}
    for key in keys:
        name = key.lower()
        target = targets.get(name, name)
        rows = result[name] = []
        if target not in positions or target in rejected:
            continue
        seen = {target}
        for j, score in sorted(_edges(map_data, positions[target]), key=lambda edge: -edge[1]):
            if len(rows) >= limit:
                break
            if canonical[j] in seen or canonical[j] in rejected:
                continue
            seen.add(canonical[j])
            point = map_data[j]
            rows.append(dict(name=canonical[j], title=point.get("t") or canonical[j],
                             sim=score, desc=point.get("s", "")))
    return result


def compute_shelves(map_data, *, marks, signals_map=None, library_repos=None, comparisons=None,
                    twin_threshold=DEFAULT_TWIN_THRESHOLD, aliases=None):
    """Accept points alone, or the artifact bundle to include twins beyond top-eight edges."""
    targets = _aliases(signals_map, aliases)

    def canonical(name):
        return targets.get(name.lower(), name.lower())

    evidence = sanity.make_evidence(marks or {}, signals_map or {}, aliases)
    files = map_data if isinstance(map_data, dict) else {"data": map_data}
    points = files["data"] or []
    names = [canonical(point["n"]) for point in points]
    library = set(map(canonical, library_repos or ()))
    library.update(names[i] for i, point in enumerate(points) if "library" in point.get("src", []))
    eligible, useful, known, quarantined = set(), set(), set(), set()
    for name in set(names):
        if evidence.signal(name).get("lineage_kind") == sanity.QUARANTINE:
            quarantined.add(name)
        if any(evidence.marks.get(key, {}).get(axis) for key in evidence.identities(name)
               for axis in ("verdict", "want", "tried", "known", "deferral")):
            known.add(name)
        if not sanity.is_eligible_positive(name, evidence=evidence):
            continue
        eligible.add(name)
        if evidence.marks.get(evidence.match(name), {}).get("verdict") == "useful":
            useful.add(name)

    edges = ((min(i, j), max(i, j), s) for i in range(len(points)) for j, s in _edges(points, i))
    twins = (files.get("meta") or {}).get("twins", [])
    candidates = {}
    close_pairs = []
    unmarked = eligible - library - known
    for i, j, score in chain(edges, twins):
        if not 0 <= i < j < len(names):
            continue
        if score >= twin_threshold:
            close_pairs.append((i, j, score))
        if score < .75:
            continue
        for name, anchor in ((names[i], names[j]), (names[j], names[i])):
            if name in unmarked and anchor in useful:
                candidates[name] = max(candidates.get(name, ()), (score, name, anchor))

    beside = []
    counts = Counter()
    for score, name, anchor in sorted(candidates.values(), reverse=True):
        if counts[anchor] < 2:
            beside.append(dict(repo=name, anchor=anchor, sim=score))
            counts[anchor] += 1
        if len(beside) == 24:
            break

    compared = set()
    for row in comparisons or ():
        pair = row
        if isinstance(row, dict):
            pair = row.get("repos") or [row.get("subject"), row.get("target")]
        if isinstance(pair, (tuple, list)) and all(isinstance(name, str) for name in pair):
            compared.update(combinations(sorted(map(canonical, pair)), 2))

    pairs = {}
    for i, j, score in close_pairs:
        a, b = names[i], names[j]
        if a == b or a in quarantined or b in quarantined:
            continue
        pair = tuple(sorted((a, b)))
        if pair in pairs and pairs[pair]["sim"] >= score:
            continue
        if a in library and b in library:
            kind = "both_in_library"
        elif a in known or b in known or a in library or b in library:
            kind = "one_known"
        else:
            kind = "unmarked_pair"
        pairs[pair] = dict(i=i, j=j, a=a, b=b, sim=score, kind=kind, compared=pair in compared)
    return dict(beside_useful=beside, near_twins=sorted(pairs.values(), key=lambda row: -row["sim"])[:MAX_TWINS])
