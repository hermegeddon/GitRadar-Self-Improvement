"""Read-only, per-request display data shared by Studio and Index."""

import json
import math
import os
import re

from gitradar_local_installs import match_repo_install_status, read_installs_cache
from gitradar_signals_core import (COLLAPSING_KINDS, read_latest_weekly_activity,
                                   read_repo_signals_map, repo_name, topics_list,
                                   read_repo_subjects_map, read_subject_relations)


SIGNAL_FIELDS = (
    "vitality_tier", "vitality_stale", "days_since_last_commit", "last_commit_date",
    "commit_days_14d", "relevance_score", "readiness_score", "star_farm_penalty",
    "platform_fit", "buy_in", "activity_kind", "activity_changed_at", "pitch_similarity",
    "lineage_kind", "canonical_repo", "canonical_display_name", "parent_repo", "parent_display_name",
    "parent_stars", "fork_count", "post_fork_commit_days",
    "head_sha", "is_archived", "has_license", "license_spdx", "test_count", "commit_count",
    "rubric_novelty", "rubric_utility", "rubric_craft", "rubric_fit", "rubric_total",
    "rubric_reads", "rubric_anchor_drift", "subjects_count",
    "hook", "doubt", "saturated", "execution_doubt",
)


def cache_path(settings, data_dir):
    folder = settings.get("paths.data_dir") or data_dir
    return settings.get("local_installs.cache_path") or os.path.join(folder, "local-installs.json")


def caution_flags(raw):
    if raw is None:
        return None
    try:
        flags = json.loads(raw)
    except (TypeError, ValueError, RecursionError):
        return None
    if isinstance(flags, list) and all(isinstance(flag, str) for flag in flags):
        return flags
    return None


def display_value(value):
    # SQLite can store blobs or infinity even in a column declared as text or real.
    if isinstance(value, bytes) or (isinstance(value, float) and not math.isfinite(value)):
        return None
    return value


def verdict_metadata(radar, name, reason_code, settings=None):
    key = name.partition("::")[0].lower()
    settings = settings or radar.SETTINGS
    folder = settings.get("paths.data_dir") or radar.DATA_DIR
    db = settings.get("signals.db_path") or os.path.join(folder, "repo-signals.sqlite")
    signal = read_repo_signals_map(db).get(key, {})
    sha = signal.get("head_sha")
    pushed = signal.get("pushed_at")
    return {"head_sha": sha if isinstance(sha, str) and re.fullmatch("[0-9a-fA-F]{7,64}", sha) else None,
            "pushed_at": pushed if radar.valid_outcome_stamp(pushed, require_timezone=True) else None,
            "reason_code": reason_code}


class DisplayData:
    def __init__(self, settings, data_dir):
        folder = settings.get("paths.data_dir") or data_dir
        db = settings.get("signals.db_path") or os.path.join(folder, "repo-signals.sqlite")
        self.signals = read_repo_signals_map(db, stale_after_days=settings.get("signals.stale_after_days", 21))
        self.subjects_by_repo, self.subjects_by_key = read_repo_subjects_map(db)
        self.subject_relations = read_subject_relations(db)
        for row in [*self.subjects_by_key.values(), *self.subject_relations]:
            for field, value in row.items():
                row[field] = display_value(value)
        self.relations_by_key = {}
        for relation in self.subject_relations:
            for key in (relation["source_key"], relation["target_key"]):
                self.relations_by_key.setdefault(key, []).append(relation)
        self.weekly = read_latest_weekly_activity(db)
        self.installs = read_installs_cache(cache_path(settings, data_dir),
                                           ttl_seconds=settings.get("local_installs.ttl_seconds", 900))

    def sanity_inputs(self, radar, comparisons, *, strict_outcomes=False):
        outcomes = radar.load_outcomes_strict() if strict_outcomes else radar.load_outcomes()
        return dict(marks=radar.resolve_all_marks(outcomes),
                    verdict_meta=radar.resolve_all_verdict_meta(outcomes), signals_map=self.signals,
                    subjects_map=self.subjects_by_key, relations=self.subject_relations,
                    installs=self.installs, comparisons=comparisons,
                    index_db_path=radar.SETTINGS.get("index.db_path"),
                    stale_days=radar.SETTINGS.get("sanity.stale_days", 90))

    def fields(self, name):
        key = name.lower() if name else None
        signal = self.signals.get(key, {}) if key else {}
        weekly = self.weekly.get(key) if key else None
        match = match_repo_install_status(self.installs, key)
        return {
            **{field: display_value(signal.get(field)) for field in SIGNAL_FIELDS},
            "subjects": [dict(row, relations=self.relations_by_key.get(row["subject_key"], []))
                         for row in self.subjects_by_repo.get(key, ())],
            "repo_relations": self.relations_by_key.get(key, []),
            "signal_pushed_at": display_value(signal.get("pushed_at")),
            "caution_flags": caution_flags(signal.get("caution_flags_json")),
            "weekly_activity": {k: display_value(v) for k, v in weekly.items()} if weekly else None,
            "install_status": match["status"],
            "install_source": match["source_kind"],
        }

    def canonical_row(self, row, native_lookup=None, scorer_fn=None):
        kind = row.get("lineage_kind")
        key = repo_name(row.get("canonical_repo"))
        if kind not in COLLAPSING_KINDS or not key or key == row["full_name"].lower():
            return row

        native = (native_lookup or {}).get(key)
        signal = {k: display_value(v) for k, v in self.signals.get(key, {}).items()}
        usable = bool(signal.get("display_name") and not signal.get("overview_error"))
        names = (signal.get("display_name"), row.get("canonical_display_name"), key)
        name = next(value for value in names if repo_name(value) == key)
        metadata = {
            "description": signal.get("description_text") or "", "stars": signal.get("stars"),
            "forks": signal.get("fork_count"), "language": signal.get("language"),
            "topics": topics_list(signal.get("topics_json")), "license": signal.get("license_spdx"),
            "created": (signal.get("repo_created_at") or "")[:10], "pushed": (signal.get("pushed_at") or "")[:10],
        }
        if native:
            card = dict(native)
            card.update({k: v for k, v in metadata.items() if v not in (None, "", [])})
        else:
            card = dict(metadata, full_name=name, html_url=f"https://github.com/{name}",
                        issues=None, score=None, classification=None, why=None)
            if not usable and kind == "renamed_or_transferred":
                card.update(description=row.get("description") or "", score=row.get("score"),
                            classification=row.get("classification"), why=row.get("why"))
            if usable and scorer_fn:
                card.update(scorer_fn(card))
        card.update(self.fields(card["full_name"]))
        card["replaced_repos"] = [{"full_name": row["full_name"], "lineage_kind": kind}]
        return card


    def pages(self, pages):
        # The markdown cache outlives this snapshot. Never attach a reading to a cached page.
        return [dict(page, **self.fields(page["repo"])) for page in pages]


def install_summary(cache):
    return {"generated_at": cache.get("generated_at"), "stale": cache["stale"],
            "missing": cache["missing"], "stats": cache.get("stats", {})}
