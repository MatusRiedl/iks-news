"""The social panel's text, the clip grouping and the new-video message. Pure functions, no I/O.

YouTube's API policy shapes the card: one row per platform, no combined totals and no numbers we
compute ourselves from API data ("+N this week"); counts are shown as the platforms give them.
"""
from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

import discord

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
# Platforms whose new uploads are announced and listed; an X post only joins a clip that matches it.
VIDEO_PLATFORMS = ("youtube", "tiktok", "instagram")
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
TEXT_BUDGET = 3800  # Discord allows 4,000 characters of text in one layout message
# The same clip on two platforms: published this close together and sharing enough words.
MATCH_WINDOW_SECONDS = 6 * 3600
MATCH_MIN_SHARED = 2
MATCH_MIN_OVERLAP = 0.5

_MARKDOWN = re.compile(r"([\\*_`~|>#\-\[\]()<])")
_URL = re.compile(r"https?://\S+")
_WORD = re.compile(r"[a-z0-9]+")
_LETTERS_THEN_NUMBER = re.compile(r"\b([a-z]+) (\d+)\b")
_STOPWORDS = frozenset(
    "a an and are at be by for from has have i in is it its my of on or our so that the this to was we what "
    "when who why with you your vs shorts short fyp foryou foryoupage viral reel reels tiktok youtube".split()
)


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


# --- Clip grouping -------------------------------------------------------------------


def words(text: str) -> frozenset[str]:
    """The words that identify a caption: lowercase, links and punctuation gone, '#tag' kept as 'tag',
    'NHL 19' joined to 'nhl19', filler and platform words dropped."""
    text = _URL.sub(" ", text.lower())
    text = " ".join(_WORD.findall(text))
    text = _LETTERS_THEN_NUMBER.sub(r"\1\2", text)
    return frozenset(w for w in text.split() if w not in _STOPWORDS and (len(w) > 1 or w.isdigit()))


def same_clip(a: Item, b: Item) -> bool:
    if a.platform == b.platform or abs(a.published - b.published) > MATCH_WINDOW_SECONDS:
        return False
    wa, wb = words(a.caption or a.title), words(b.caption or b.title)
    shared = len(wa & wb)
    return shared >= MATCH_MIN_SHARED and shared / max(1, min(len(wa), len(wb))) >= MATCH_MIN_OVERLAP


def group_clips(items: Iterable[Item]) -> list[list[Item]]:
    """Items grouped into clips, newest clip first. A clip starts with a video (YouTube, TikTok or an
    Instagram Reel) and holds at most one item per platform; an X post joins a clip it matches and is
    dropped otherwise."""
    ordered = sorted(items, key=lambda item: item.published, reverse=True)
    groups: list[list[Item]] = []
    for item in (i for i in ordered if i.platform in VIDEO_PLATFORMS):
        target = next(
            (g for g in groups if all(m.platform != item.platform for m in g) and same_clip(g[0], item)), None
        )
        if target is None:
            groups.append([item])
        else:
            target.append(item)
    for item in (i for i in ordered if i.platform not in VIDEO_PLATFORMS):
        target = next(
            (g for g in groups if all(m.platform != item.platform for m in g) and same_clip(g[0], item)), None
        )
        if target is not None:
            target.append(item)
    for group in groups:
        group.sort(key=lambda item: ORDER.index(item.platform))
    return groups


def lead(group: list[Item]) -> Item:
    """The item whose title and picture represent the clip (YouTube first: its titles and thumbnails last)."""
    return min(group, key=lambda item: ORDER.index(item.platform))


# --- The card ------------------------------------------------------------------------


def render_entry(group: list[Item]) -> str:
    first = lead(group)
    links = []
    for item in group:
        name = PLATFORMS[item.platform][1]
        if item.views is not None:
            views = f" {_count_text('views', item.views)}"
        elif item.likes is not None:
            views = f" {_count_text('likes', item.likes)}"
        else:
            views = ""
        links.append(f"[{name}]({item.url}){views}")
    published = min(item.published for item in group)
    return f"**{_escape(short_title(first.title or 'Untitled'))}**\n-# {' · '.join(links)} · <t:{int(published)}:R>"


def render_panel(
    title: str,
    rows: list[Row],
    items: Iterable[Item],
    profiles: Mapping[str, str],
    checked_at: float,
) -> Panel:
    header = "\n".join([f"## 📣 {_escape(title)}", *(render_row(row) for row in rows)])
    entries = [render_entry(group) for group in group_clips(items)[:ENTRIES_SHOWN]]
    buttons = tuple(
        (PLATFORMS[p][1], profiles[p]) for p in ORDER if p != "discord" and profiles.get(p)
    )[:5]
    footer = f"-# Updated <t:{int(checked_at)}:R>"
    while True:  # long share links on four platforms could pass Discord's limit: drop the oldest entries
        videos = "\n".join(["### 🎬 Latest videos", *entries]) if entries else "### 🎬 Latest videos\nNone yet."
        panel = Panel(COLOUR, ((header,), (videos,)), buttons, footer)
        if panel.text_length() <= TEXT_BUDGET or not entries:
            return panel
        entries.pop()


# --- The new-video message ---------------------------------------------------------------


THUMBNAIL_NAME = "thumbnail.jpg"


def build_announcement(group: list[Item], *, role_id: int | None, has_thumbnail: bool) -> discord.ui.LayoutView:
    """'New video' with the clip's title, its picture (sent as an attachment, so the link never expires)
    and a button per platform."""
    first = lead(group)
    lines = ["### 🎬 New video", f"**{_escape(short_title(first.title or 'Untitled', 200))}**"]
    if role_id is not None:
        lines.append(f"<@&{role_id}>")
    view = discord.ui.LayoutView(timeout=None)
    container = discord.ui.Container(accent_colour=COLOUR)
    container.add_item(discord.ui.TextDisplay("\n".join(lines)))
    if has_thumbnail:
        container.add_item(discord.ui.MediaGallery(discord.MediaGalleryItem(f"attachment://{THUMBNAIL_NAME}")))
    buttons = []
    for item in group:
        name = PLATFORMS[item.platform][1]
        label = f"Watch on {name}" if item is first else name
        buttons.append(discord.ui.Button(style=discord.ButtonStyle.link, label=label, url=item.url))
    container.add_item(discord.ui.ActionRow(*buttons[:5]))
    view.add_item(container)
    return view
