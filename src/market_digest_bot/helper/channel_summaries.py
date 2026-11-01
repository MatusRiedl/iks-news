"""Rolling per-channel summaries for the helper bot.

Each channel keeps four short texts that are rewritten in place, never appended to:
- day: the last day with messages
- week: the last 7 days, rewritten after every day with messages
- month: the last 30 days, rewritten from the week on Sundays and at month end
- year: the last 12 months, rewritten from the month at month end

Every rewrite drops points that fell out of its window, so the stored text stays the
same size however long the server runs. A window nobody touched for its whole length
is cleared.
"""
from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, fields, replace
from datetime import date, timedelta
from pathlib import Path

from ..context_summarizer import _format_messages_for_prompt
from ..storage import atomic_write_json

LOGGER = logging.getLogger("market_digest_bot.helper")

# summarize(system, user) -> text
Summarize = Callable[[str, str], Awaitable[str]]

BACKFILL_DAYS = 30
_DAY_INPUT_CHARS = 12_000
_BLOCK_CHARS = 16_000
_EXPIRE_DAYS = {"day": 7, "week": 7, "month": 30, "year": 365}

SYSTEM = (
    "You keep short rolling summaries of a Discord server's channels for the server's AI helper. "
    "Write in English, whatever language the messages are in. "
    "Output only bullet points starting with '- ': no headings, no intro, no closing line. "
    "Be factual: who asked, reported, decided or answered what, and what is still open. "
    "Use people's display names. Skip greetings and small talk unless nothing else happened."
)


def _label(day: date) -> str:
    return f"{day.day} {day:%b %Y}"


@dataclass
class ChannelSummary:
    channel_name: str = ""
    processed_through: date | None = None
    day_date: date | None = None
    day: str = ""
    week: str = ""
    week_updated: date | None = None
    month: str = ""
    month_updated: date | None = None
    year: str = ""
    year_updated: date | None = None

    def is_empty(self) -> bool:
        return not (self.day or self.week or self.month or self.year)

    def last_activity(self) -> date:
        dates = [d for d in (self.day_date, self.week_updated, self.month_updated, self.year_updated) if d]
        return max(dates, default=date.min)

    def to_dict(self) -> dict:
        return {key: value.isoformat() if isinstance(value, date) else value for key, value in asdict(self).items()}

    @classmethod
    def from_dict(cls, raw: dict) -> ChannelSummary:
        values = {}
        for field in fields(cls):
            value = raw.get(field.name)
            if field.type == "str":
                values[field.name] = value if isinstance(value, str) else ""
            else:
                try:
                    values[field.name] = date.fromisoformat(value) if value else None
                except (TypeError, ValueError):
                    values[field.name] = None
        return cls(**values)


class SummaryStore:
    """One JSON file per channel under `directory`, cached in memory."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self._cache: dict[int, ChannelSummary] = {}
        self._loaded = False

    def _load_all(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        if not self.directory.is_dir():
            return
        for path in self.directory.glob("*.json"):
            try:
                self._cache[int(path.stem)] = ChannelSummary.from_dict(json.loads(path.read_text(encoding="utf-8")))
            except (ValueError, OSError, AttributeError):
                LOGGER.warning("Ignoring unreadable channel summary %s", path.name)

    def get(self, channel_id: int) -> ChannelSummary:
        self._load_all()
        return self._cache.get(channel_id) or ChannelSummary()

    def save(self, channel_id: int, summary: ChannelSummary) -> None:
        self._load_all()
        atomic_write_json(self.directory / f"{channel_id}.json", summary.to_dict())
        self._cache[channel_id] = summary

    def count(self) -> int:
        self._load_all()
        return sum(1 for summary in self._cache.values() if not summary.is_empty())


def _day_prompt(channel_name: str, day: date, formatted: str, count: int) -> str:
    return (
        f"Channel #{channel_name}. Messages from {day:%A} {_label(day)} ({count}, times in UTC):\n{formatted}\n\n"
        "Summarize the day in at most 5 bullets of at most 15 words each."
    )


def _week_prompt(channel_name: str, summary: ChannelSummary, day: date, day_text: str) -> str:
    start = day - timedelta(days=6)
    current = summary.week or "(nothing yet)"
    return (
        f"Channel #{channel_name}. Current summary of the last 7 days:\n{current}\n\n"
        f"New day, {_label(day)}:\n{day_text}\n\n"
        f"Rewrite the summary so it covers {_label(start)} to {_label(day)}. Merge in the new day, "
        f"drop points dated before {_label(start)}, and combine related points. "
        "Start each bullet with its date, like '19 Oct:'. At most 7 bullets of at most 15 words each."
    )


def _month_prompt(channel_name: str, summary: ChannelSummary, day: date) -> str:
    start = day - timedelta(days=29)
    current = summary.month or "(nothing yet)"
    return (
        f"Channel #{channel_name}. Current summary of the last 30 days:\n{current}\n\n"
        f"Summary of the last 7 days, up to {_label(summary.week_updated or day)}:\n{summary.week}\n\n"
        f"Rewrite the 30-day summary so it covers {_label(start)} to {_label(day)}. Merge in the last 7 days, "
        f"drop points dated before {_label(start)}, and keep what matters most. "
        "Start each bullet with its date or date range, like '12-19 Oct:'. "
        "At most 8 bullets of at most 15 words each."
    )


def _year_prompt(channel_name: str, summary: ChannelSummary, day: date) -> str:
    months = day.year * 12 + day.month - 1 - 11
    first_month = date(months // 12, months % 12 + 1, 1)
    current = summary.year or "(nothing yet)"
    return (
        f"Channel #{channel_name}. Current summary of the last 12 months:\n{current}\n\n"
        f"Summary of the last 30 days, up to {_label(summary.month_updated or day)}:\n{summary.month}\n\n"
        f"Rewrite the 12-month summary so it covers {first_month:%b %Y} to {day:%b %Y}. "
        f"Merge in the last 30 days, drop points from before {first_month:%b %Y}, and keep only what is still useful. "
        "Start each bullet with its month, like 'Oct 2026:'. At most 8 bullets of at most 15 words each."
    )


async def advance_day(
    summary: ChannelSummary,
    *,
    channel_name: str,
    day: date,
    messages: list[dict],
    summarize: Summarize,
) -> ChannelSummary:
    """Fold one finished UTC day into a copy of `summary`.

    A failed model call raises, so the caller keeps the stored summary and retries the
    day on the next run. An empty model reply keeps the previous text.
    """
    updated = replace(summary, channel_name=channel_name)
    formatted = _format_messages_for_prompt(messages, max_chars=_DAY_INPUT_CHARS)
    if formatted:
        day_text = (await summarize(SYSTEM, _day_prompt(channel_name, day, formatted, len(messages)))).strip()
        if day_text:
            updated.day, updated.day_date = day_text, day
            week = (await summarize(SYSTEM, _week_prompt(channel_name, updated, day, day_text))).strip()
            if week:
                updated.week, updated.week_updated = week, day

    month_end = (day + timedelta(days=1)).day == 1
    week_is_newer = updated.week_updated is not None and (
        updated.month_updated is None or updated.month_updated < updated.week_updated
    )
    if (day.weekday() == 6 or month_end) and updated.week and week_is_newer:
        month = (await summarize(SYSTEM, _month_prompt(channel_name, updated, day))).strip()
        if month:
            updated.month, updated.month_updated = month, day

    month_is_newer = updated.month_updated is not None and (
        updated.year_updated is None or updated.year_updated < updated.month_updated
    )
    if month_end and updated.month and month_is_newer:
        year = (await summarize(SYSTEM, _year_prompt(channel_name, updated, day))).strip()
        if year:
            updated.year, updated.year_updated = year, day

    _expire(updated, day)
    updated.processed_through = day
    return updated


def _expire(summary: ChannelSummary, today: date) -> None:
    for name, stamp in (
        ("day", "day_date"),
        ("week", "week_updated"),
        ("month", "month_updated"),
        ("year", "year_updated"),
    ):
        updated = getattr(summary, stamp)
        if updated is not None and (today - updated).days >= _EXPIRE_DAYS[name]:
            setattr(summary, name, "")
            setattr(summary, stamp, None)


def first_day_to_process(summary: ChannelSummary, yesterday: date) -> date:
    """The next day to fold in, never more than BACKFILL_DAYS back."""
    earliest = yesterday - timedelta(days=BACKFILL_DAYS - 1)
    if summary.processed_through is None:
        return earliest
    return max(summary.processed_through + timedelta(days=1), earliest)


def _section(title: str, text: str, stamp: date | None) -> str:
    return f"{title} (as of {_label(stamp)}):\n{text}" if text and stamp else ""


def format_server_summaries(current_channel_id: int | None, summaries: dict[int, ChannelSummary]) -> str | None:
    """The `<server_history>` block: every window of the current channel, then the
    7- and 30-day windows of the other channels, most recently active first."""
    blocks: list[str] = []
    current = summaries.get(current_channel_id) if current_channel_id is not None else None
    if current is not None and not current.is_empty():
        parts = [
            _section("Last active day", current.day, current.day_date),
            _section("Last 7 days", current.week, current.week_updated),
            _section("Last 30 days", current.month, current.month_updated),
            _section("Last 12 months", current.year, current.year_updated),
        ]
        blocks.append(f"## This channel, #{current.channel_name}\n" + "\n\n".join(p for p in parts if p))

    others = sorted(
        (
            (channel_id, summary)
            for channel_id, summary in summaries.items()
            if channel_id != current_channel_id and (summary.week or summary.month)
        ),
        key=lambda item: item[1].last_activity(),
        reverse=True,
    )
    used = sum(len(block) for block in blocks)
    for _, summary in others:
        parts = [
            _section("Last 7 days", summary.week, summary.week_updated),
            _section("Last 30 days", summary.month, summary.month_updated),
        ]
        block = f"## #{summary.channel_name}\n" + "\n\n".join(p for p in parts if p)
        if used + len(block) > _BLOCK_CHARS:
            break
        blocks.append(block)
        used += len(block)
    return "\n\n".join(blocks) or None
