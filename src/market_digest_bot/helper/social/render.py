"""The social card and the newest-video message as `Panel`s. Pure functions, no I/O.

YouTube's API policy shapes the card: one row per platform, no combined totals and no numbers we
compute ourselves from API data ("+N this week"); counts are shown as the platforms give them.
Videos come from YouTube only; the other platforms carry the same clips.
"""
from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from ..panel import Panel
from .sources import Item

PLATFORMS: dict[str, tuple[str, str]] = {
    "youtube": ("▶️", "YouTube"),
    "tiktok": ("🎵", "TikTok"),
    "instagram": ("📸", "Instagram"),
    "x": ("✖️", "X"),
    "discord": ("💬", "Discord"),
}
ORDER = tuple(PLATFORMS)
_UNITS = {
    "subscribers": ("subscriber", "subscribers"),
    "followers": ("follower", "followers"),
    "views": ("view", "views"),
    "likes": ("like", "likes"),
    "videos": ("video", "videos"),
    "posts": ("post", "posts"),
    "members": ("member", "members"),
    "online": ("online", "online"),
}
COLOUR = 0x5865F2
ENTRIES_SHOWN = 5
TITLE_CAP = 90

_MARKDOWN = re.compile(r"([\\*_`~|>#\-\[\]()<])")


@dataclass(frozen=True, slots=True)
class Row:
    """One platform's line: its counts, when they were fetched, and whether they are out of date."""

    platform: str
    counts: tuple[tuple[str, int], ...] | None
    stale_since: float | None = None
    notice: str | None = None  # e.g. "sign-in runs out in 9 days"


def _escape(text: str) -> str:
    return _MARKDOWN.sub(r"\\\1", text)


def short_title(text: str, cap: int = TITLE_CAP) -> str:
    line = " ".join(text.split())
    return line if len(line) <= cap else line[: cap - 1].rstrip() + "…"


def format_count(value: int) -> str:
    """1,234 below ten thousand, then 12.3K, 123K, 1.2M (a display format, not a new number)."""
    if value < 10_000:
        return f"{value:,}"
    for size, suffix in ((1_000_000_000, "B"), (1_000_000, "M"), (1_000, "K")):
        if value >= size:
            scaled = value / size
            text = f"{scaled:.1f}" if scaled < 100 else f"{scaled:.0f}"
            return text.removesuffix(".0") + suffix
    return str(value)


def _count_text(name: str, value: int) -> str:
    singular, plural = _UNITS.get(name, (name, name))
    return f"{format_count(value)} {singular if value == 1 else plural}"


def render_row(row: Row) -> str:
    emoji, name = PLATFORMS[row.platform]
    if row.counts is None:
        text = f"{emoji} **{name}** · checking…"
    elif not row.counts:
        text = f"{emoji} **{name}** · numbers not available"
    else:
        text = f"{emoji} **{name}** · " + " · ".join(_count_text(k, v) for k, v in row.counts)
    if row.stale_since is not None:
        text += f"\n-# last updated <t:{int(row.stale_since)}:R>"
    if row.notice:
        text += f"\n-# ⚠️ {row.notice}"
    return text


def newest_first(items: Iterable[Item]) -> list[Item]:
    return sorted(items, key=lambda item: item.published, reverse=True)


def _video_line(item: Item) -> str:
    """'288 views · 2 hours ago' (Discord shows the time in each reader's own zone)."""
    parts = [f"<t:{int(item.published)}:R>"]
    if item.views is not None:
        parts.insert(0, _count_text("views", item.views))
    return " · ".join(parts)


# --- The card ------------------------------------------------------------------------


def render_entry(item: Item) -> str:
    title = _escape(short_title(item.title or "Untitled"))
    return f"**{title}**\n-# {_video_line(item)} · [Watch]({item.url})"


def render_panel(
    title: str,
    rows: list[Row],
    items: Iterable[Item],
    profiles: Mapping[str, str],
    checked_at: float,
) -> Panel:
    header = "\n".join([f"## 📣 {_escape(title)}", *(render_row(row) for row in rows)])
    entries = [render_entry(item) for item in newest_first(items)[:ENTRIES_SHOWN]]
    videos = "\n".join(["### 🎬 Latest videos", *(entries or ["None yet."])])
    buttons = tuple(
        (PLATFORMS[p][1], profiles[p]) for p in ORDER if p != "discord" and profiles.get(p)
    )[:5]
    return Panel(COLOUR, ((header,), (videos,)), buttons, f"-# Updated <t:{int(checked_at)}:R>")


# --- The newest-video message ----------------------------------------------------------


def render_newest(item: Item | None, checked_at: float) -> Panel:
    """The second message: the newest video with its picture and a watch button. YouTube's picture links
    stay valid, so the picture is shown by URL and the message can be edited for weeks."""
    footer = f"-# Updated <t:{int(checked_at)}:R>"
    if item is None:
        return Panel(COLOUR, (("### 🎬 Newest video\nNone yet.",),), (), footer)
    text = "\n".join([
        "### 🎬 Newest video",
        f"**{_escape(short_title(item.title or 'Untitled', 200))}**",
        f"-# {_video_line(item)}",
    ])
    picture = item.thumbnail if item.thumbnail and item.thumbnail.startswith("https://") else None
    button = (f"Watch on {PLATFORMS[item.platform][1]}", item.url)
    return Panel(COLOUR, ((text,),), (button,), footer, image=picture)
