"""The owner's own answers, which the helper reuses before reading any code.

Entries come from three places:
- "reply": the owner replied to someone's question in an allowed guild
- "correction": the owner replied to one of the bot's answers
- "manual": /remember or the "Remember as answer" message command
"""
from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path

from ..storage import atomic_write_json
from .knowledge import query_terms

LOGGER = logging.getLogger("market_digest_bot.helper")

# Shorter replies ("thanks", "lol", "yes") are chatter, not answers.
MIN_CAPTURE_CHARS = 15
MAX_ENTRIES = 5000
_SOURCE_BONUS = {"correction": 3, "manual": 2, "reply": 0}


@dataclass(slots=True)
class MemoryEntry:
    id: int
    question: str
    answer: str
    source: str
    created_at: str
    guild_id: int | None = None
    channel_id: int | None = None
    message_id: int | None = None


def is_capturable(answer: str) -> bool:
    return len(answer.strip()) >= MIN_CAPTURE_CHARS


class MemoryStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._entries: list[MemoryEntry] = []
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            LOGGER.exception("Helper memory at %s is unreadable; starting empty", self.path)
            return
        for item in raw.get("entries", []):
            try:
                self._entries.append(MemoryEntry(**item))
            except TypeError:
                LOGGER.warning("Skipping malformed memory entry %r", item)

    def _save(self) -> None:
        atomic_write_json(self.path, {"entries": [asdict(entry) for entry in self._entries]})

    def __len__(self) -> int:
        return len(self._entries)

    def add(
        self,
        question: str,
        answer: str,
        *,
        source: str,
        guild_id: int | None = None,
        channel_id: int | None = None,
        message_id: int | None = None,
    ) -> MemoryEntry | None:
        answer = answer.strip()
        if not answer:
            return None
        if message_id is not None and any(entry.message_id == message_id for entry in self._entries):
            return None
        entry = MemoryEntry(
            id=max((e.id for e in self._entries), default=0) + 1,
            question=question.strip(),
            answer=answer,
            source=source,
            created_at=datetime.now(UTC).isoformat(timespec="seconds"),
            guild_id=guild_id,
            channel_id=channel_id,
            message_id=message_id,
        )
        self._entries.append(entry)
        if len(self._entries) > MAX_ENTRIES:
            self._entries = self._entries[-MAX_ENTRIES:]
        self._save()
        return entry

    def forget(self, entry_id: int) -> bool:
        before = len(self._entries)
        self._entries = [entry for entry in self._entries if entry.id != entry_id]
        if len(self._entries) == before:
            return False
        self._save()
        return True

    def recent(self, limit: int = 10) -> list[MemoryEntry]:
        return list(reversed(self._entries[-limit:]))

    def search(self, query: str, *, limit: int = 5) -> list[MemoryEntry]:
        terms = query_terms(query)
        if not terms:
            return []
        scored: list[tuple[int, int, MemoryEntry]] = []
        for entry in self._entries:
            question = entry.question.lower()
            answer = entry.answer.lower()
            distinct = sum(1 for term in terms if term in question or term in answer)
            if not distinct:
                continue
            score = (
                4 * distinct
                + 2 * sum(question.count(term) for term in terms)
                + sum(answer.count(term) for term in terms)
                + _SOURCE_BONUS.get(entry.source, 0)
            )
            scored.append((score, entry.id, entry))
        # Newer entries win ties, so a correction beats the answer it corrects.
        scored.sort(key=lambda item: (-item[0], -item[1]))
        return [entry for _, _, entry in scored[:limit]]


def format_entries(entries: list[MemoryEntry]) -> str:
    blocks = []
    for entry in entries:
        question = entry.question or "(no question recorded)"
        blocks.append(f"#{entry.id} ({entry.source}, {entry.created_at[:10]})\nQ: {question}\nA: {entry.answer}")
    return "\n\n".join(blocks)
