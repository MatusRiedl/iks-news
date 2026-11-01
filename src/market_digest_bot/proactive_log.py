"""
Persistent per-channel log of the bot's proactive statements.

Stored as: {log_dir}/{channel_id}.json
Each entry: {"ts": "<ISO-8601 UTC>", "content": "<reply text>"}

Entries older than KEEP_DAYS are pruned on every read so the file stays small.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .storage import atomic_write_json

KEEP_DAYS = 7
MAX_STATEMENTS = 20  # only the most recent N entries are injected into the prompt
LOGGER = logging.getLogger("market_digest_bot.proactive_log")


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


def load_recent(
    log_dir: Path,
    channel_id: int,
    days_back: int = KEEP_DAYS,
    max_statements: int = MAX_STATEMENTS,
) -> list[str]:
    """Return the most recent statement strings for this channel within *days_back* days.

    At most *max_statements* entries are returned (the newest ones), so the
    injected prompt block stays small regardless of how often the bot fires.
    """
    path = _log_path(log_dir, channel_id)
    if not path.exists():
        return []

    try:
        entries: list[dict] = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        LOGGER.warning("Could not read proactive log %s", path)
        return []

    cutoff = datetime.now(timezone.utc) - timedelta(days=days_back)
    fresh = _fresh(entries, cutoff)

    if len(fresh) < len(entries):
        _write(path, fresh)

    # Return only the most recent N so the system prompt block stays concise
    return [e["content"] for e in fresh[-max_statements:]]


def count_since(log_dir: Path, channel_id: int, since: datetime) -> int:
    """Count entries logged at or after *since*, for enforcing a daily post cap.

    The cadence schedule alone does not bound posts per day, because a short
    random interval can fire many times over a long active day.
    """
    path = _log_path(log_dir, channel_id)
    if not path.exists():
        return 0

    try:
        entries: list[dict] = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        LOGGER.warning("Could not read proactive log %s", path)
        return 0

    return len(_fresh(entries, since))


def append(log_dir: Path, channel_id: int, content: str) -> None:
    """Append a bot statement to the channel log."""
    log_dir.mkdir(parents=True, exist_ok=True)
    path = _log_path(log_dir, channel_id)

    try:
        entries: list[dict] = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
    except (json.JSONDecodeError, OSError):
        LOGGER.warning("Could not read proactive log %s for append, starting fresh", path)
        entries = []

    entries.append({"ts": datetime.now(timezone.utc).isoformat(), "content": content})
    _write(path, entries)
