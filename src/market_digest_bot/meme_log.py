"""
Persistent per-channel log of posted WSB meme post IDs.

Stored as: {log_dir}/{channel_id}.json
Each entry: {"post_id": "<reddit_id>", "ts": "<ISO-8601 UTC>"}

Entries older than KEEP_DAYS are pruned on every read so the file stays small.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .storage import atomic_write_json

KEEP_DAYS = 30
LOGGER = logging.getLogger("market_digest_bot.meme_log")


def _log_path(log_dir: Path, channel_id: int) -> Path:
    return log_dir / f"{channel_id}.json"


def _write(path: Path, entries: list[dict]) -> None:
    atomic_write_json(path, entries)


def _fresh(entries: list[dict], cutoff: datetime) -> list[dict]:
    """Entries at or after *cutoff*; a malformed entry is dropped instead of raising."""
    fresh = []
    for entry in entries:
        try:
            if datetime.fromisoformat(entry["ts"]) >= cutoff:
                fresh.append(entry)
        except (KeyError, TypeError, ValueError):
            continue
    return fresh


def load_posted_ids(log_dir: Path, channel_id: int) -> set[str]:
    """Return the set of Reddit post IDs already posted to this channel."""
    path = _log_path(log_dir, channel_id)
    if not path.exists():
        return set()

    try:
        entries: list[dict] = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        LOGGER.warning("Could not read meme log %s", path)
        return set()

    cutoff = datetime.now(timezone.utc) - timedelta(days=KEEP_DAYS)
    fresh = _fresh(entries, cutoff)

    if len(fresh) < len(entries):
        _write(path, fresh)

    return {e["post_id"] for e in fresh}


def mark_posted(log_dir: Path, channel_id: int, post_id: str) -> None:
    """Record that a meme post has been shared to this channel."""
    log_dir.mkdir(parents=True, exist_ok=True)
    path = _log_path(log_dir, channel_id)

    try:
        entries: list[dict] = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
    except (json.JSONDecodeError, OSError):
        LOGGER.warning("Could not read meme log %s for append, starting fresh", path)
        entries = []

    entries.append({"post_id": post_id, "ts": datetime.now(timezone.utc).isoformat()})
    _write(path, entries)
