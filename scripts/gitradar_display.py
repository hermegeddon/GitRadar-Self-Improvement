"""Read-only, per-request display data shared by Studio and Index."""

import json
import math
import os

from gitradar_local_installs import match_repo_install_status, read_installs_cache
from gitradar_signals_core import read_latest_weekly_activity, read_repo_signals_map


SIGNAL_FIELDS = (
    "vitality_tier", "vitality_stale", "days_since_last_commit", "last_commit_date",
    "commit_days_14d", "relevance_score", "readiness_score", "star_farm_penalty",
    "platform_fit", "buy_in", "activity_kind", "activity_changed_at", "pitch_similarity",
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


class DisplayData:
    def __init__(self, settings, data_dir):
        folder = settings.get("paths.data_dir") or data_dir
        db = settings.get("signals.db_path") or os.path.join(folder, "repo-signals.sqlite")
        self.signals = read_repo_signals_map(db, stale_after_days=settings.get("signals.stale_after_days", 21))
        self.weekly = read_latest_weekly_activity(db)
        self.installs = read_installs_cache(cache_path(settings, data_dir),
                                           ttl_seconds=settings.get("local_installs.ttl_seconds", 900))

    def fields(self, name):
        key = name.lower() if name else None
        signal = self.signals.get(key, {}) if key else {}
        weekly = self.weekly.get(key) if key else None
        match = match_repo_install_status(self.installs, key)
        return {
            **{field: display_value(signal.get(field)) for field in SIGNAL_FIELDS},
            "caution_flags": caution_flags(signal.get("caution_flags_json")),
            "weekly_activity": {k: display_value(v) for k, v in weekly.items()} if weekly else None,
            "install_status": match["status"],
            "install_source": match["source_kind"],
        }

    def pages(self, pages):
        # The markdown cache outlives this snapshot. Never attach a reading to a cached page.
        return [dict(page, **self.fields(page["repo"])) for page in pages]


def install_summary(cache):
    return {"generated_at": cache.get("generated_at"), "stale": cache["stale"],
            "missing": cache["missing"], "stats": cache.get("stats", {})}
