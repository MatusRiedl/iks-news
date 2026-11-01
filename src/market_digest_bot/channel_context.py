"""
Per-channel multi-granularity context summaries for the proactive AI bot.

Stored as: {data_dir}/channel_context/{channel_id}.json

Four layers (smallest → largest granularity):
  daily_summaries   — per-day bullets for the last 14 days
  weekly_summaries  — per-week bullets for the last 12 weeks
  monthly_summaries — per-month bullets for the last 24 months
  yearly_summaries  — per-year bullets, kept indefinitely
  historical_summary / member_profiles — long-term, set infrequently
"""
from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass, field
from datetime import date
from pathlib import Path

LOGGER = logging.getLogger("market_digest_bot.channel_context")

_DAILY_KEEP   = 14
_WEEKLY_KEEP  = 12
_MONTHLY_KEEP = 24
# yearly: keep all


@dataclass
class ContextSummary:
    historical_summary: str | None = None
    historical_generated_at: str | None = None
    member_profiles: str | None = None
    member_profiles_generated_at: str | None = None
    daily_summaries: dict[str, str] = field(default_factory=dict)    # "YYYY-MM-DD"
    daily_generated_at: str | None = None
    weekly_summaries: dict[str, str] = field(default_factory=dict)   # "YYYY-MM-DD" (Monday)
    weekly_generated_at: str | None = None
    monthly_summaries: dict[str, str] = field(default_factory=dict)  # "YYYY-MM"
    monthly_generated_at: str | None = None
    yearly_summaries: dict[str, str] = field(default_factory=dict)   # "YYYY"
    yearly_generated_at: str | None = None


def _context_path(data_dir: Path, channel_id: int) -> Path:
    return data_dir / "channel_context" / f"{channel_id}.json"


def load_context(data_dir: Path, channel_id: int) -> ContextSummary:
    path = _context_path(data_dir, channel_id)
    if not path.exists():
        return ContextSummary()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        # Explicit field access so unknown keys in old JSON (today_*, halfyear_*) are silently ignored.
        return ContextSummary(
            historical_summary=raw.get("historical_summary"),
            historical_generated_at=raw.get("historical_generated_at"),
            member_profiles=raw.get("member_profiles"),
            member_profiles_generated_at=raw.get("member_profiles_generated_at"),
            daily_summaries=raw.get("daily_summaries") or {},
            daily_generated_at=raw.get("daily_generated_at"),
            weekly_summaries=raw.get("weekly_summaries") or {},
            weekly_generated_at=raw.get("weekly_generated_at"),
            monthly_summaries=raw.get("monthly_summaries") or {},
            monthly_generated_at=raw.get("monthly_generated_at"),
            yearly_summaries=raw.get("yearly_summaries") or {},
            yearly_generated_at=raw.get("yearly_generated_at"),
        )
    except (json.JSONDecodeError, OSError, KeyError):
        LOGGER.warning("Could not read channel context %s — returning defaults", path)
        return ContextSummary()


def save_context(data_dir: Path, channel_id: int, summary: ContextSummary) -> None:
    path = _context_path(data_dir, channel_id)
    path.parent.mkdir(parents=True, exist_ok=True)

    summary = _prune(summary)

    tmp = path.with_suffix(".tmp")
    tmp.write_text(
        json.dumps(asdict(summary), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    tmp.replace(path)


def _prune(summary: ContextSummary) -> ContextSummary:
    for attr, keep in [
        ("daily_summaries", _DAILY_KEEP),
        ("weekly_summaries", _WEEKLY_KEEP),
        ("monthly_summaries", _MONTHLY_KEEP),
    ]:
        d = getattr(summary, attr)
        if len(d) > keep:
            keys = sorted(d)[-keep:]
            setattr(summary, attr, {k: d[k] for k in keys})
    # yearly_summaries: no pruning
    return summary


def _day_label(iso_date: str) -> str:
    try:
        d = date.fromisoformat(iso_date)
        return f"{d.strftime('%b')} {d.day}"
    except ValueError:
        return iso_date


def _week_label(iso_date: str) -> str:
    try:
        d = date.fromisoformat(iso_date)
        return f"Week of {d.strftime('%b')} {d.day}"
    except ValueError:
        return f"Week of {iso_date}"


def _month_label(month_key: str) -> str:
    try:
        y, m = map(int, month_key.split("-"))
        return f"{date(y, m, 1).strftime('%b')} {y}"
    except (ValueError, TypeError):
        return month_key


def format_context_block(summary: ContextSummary) -> str | None:
    body = _inner_context_parts(summary)
    if body is None:
        return None
    return f"--- CHANNEL CONTEXT ---\n{body}\n--- END CHANNEL CONTEXT ---"


def _inner_context_parts(summary: ContextSummary) -> str | None:
    """Full context body without the outer --- markers (used for cross-channel formatting)."""
    parts: list[str] = []

    if summary.daily_summaries:
        lines = [
            f"{_day_label(k)}: {summary.daily_summaries[k].strip()}"
            for k in sorted(summary.daily_summaries, reverse=True)
        ]
        parts.append("[Last 14 days]\n" + "\n".join(lines))

    if summary.weekly_summaries:
        lines = [
            f"{_week_label(k)}: {summary.weekly_summaries[k].strip()}"
            for k in sorted(summary.weekly_summaries, reverse=True)
        ]
        parts.append("[Last 12 weeks]\n" + "\n".join(lines))

    if summary.monthly_summaries:
        lines = [
            f"{_month_label(k)}: {summary.monthly_summaries[k].strip()}"
            for k in sorted(summary.monthly_summaries, reverse=True)
        ]
        parts.append("[Last 24 months]\n" + "\n".join(lines))

    if summary.yearly_summaries:
        lines = [
            f"{k}: {summary.yearly_summaries[k].strip()}"
            for k in sorted(summary.yearly_summaries, reverse=True)
        ]
        parts.append("[Yearly]\n" + "\n".join(lines))

    if summary.historical_summary:
        parts.append(f"[All-time summary]\n{summary.historical_summary.strip()}")

    if summary.member_profiles:
        parts.append(f"[Member profiles]\n{summary.member_profiles.strip()}")

    return "\n\n".join(parts) if parts else None


def _format_compact_block(summary: ContextSummary) -> str | None:
    """Compact format for non-current channels in cross-channel context."""
    parts: list[str] = []

    if summary.member_profiles:
        parts.append(f"[Members]\n{summary.member_profiles.strip()[:400]}")

    if summary.daily_summaries:
        lines = [
            f"{_day_label(k)}: {summary.daily_summaries[k].strip()}"
            for k in sorted(summary.daily_summaries, reverse=True)[:3]
        ]
        if lines:
            parts.append("[Recent days]\n" + "\n".join(lines))

    if summary.weekly_summaries:
        lines = [
            f"{_week_label(k)}: {summary.weekly_summaries[k].strip()}"
            for k in sorted(summary.weekly_summaries, reverse=True)[:4]
        ]
        if lines:
            parts.append("[Recent weeks]\n" + "\n".join(lines))

    return "\n\n".join(parts) if parts else None


def format_cross_channel_block(
    current_channel_name: str,
    current_summary: ContextSummary,
    other_channels: dict[str, ContextSummary],
) -> str | None:
    """Cross-channel context block for @mention responses."""
    sections: list[str] = []

    current_inner = _inner_context_parts(current_summary)
    if current_inner:
        sections.append(f"[#{current_channel_name} — current channel]\n{current_inner}")

    for ch_name, summary in sorted(other_channels.items()):
        compact = _format_compact_block(summary)
        if compact:
            sections.append(f"[#{ch_name}]\n{compact}")

    if not sections:
        return None

    body = "\n\n".join(sections)
    return f"--- SERVER CHANNEL HISTORY ---\n{body}\n--- END SERVER CHANNEL HISTORY ---"
