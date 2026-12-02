"""Social media panel: one message in a read-only channel with each account's numbers and the latest
videos, edited every HELPER_SOCIAL_INTERVAL_SECONDS, plus a short message per new video in another channel.

- A platform appears when its settings are complete (see helper/config.py). Its row keeps the last good
  numbers when a fetch fails and says how old they are after STALE_AFTER_POLLS failed polls.
- The first successful fetch of a platform only records what exists, so adding a platform later never
  announces its old videos. A new video waits one poll, so the same clip on another platform joins the
  same message; a match that shows up later edits that message instead of posting another.
- Only videos published in the last ANNOUNCE_MAX_AGE_SECONDS are announced, at most ANNOUNCE_PER_POLL
  per poll. Stats are overwritten every poll and dropped after KEEP_STATS_SECONDS (YouTube API policy).
"""
from __future__ import annotations

import asyncio
import io
import json
import logging
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import discord
import httpx
from discord import app_commands
from discord.ext import commands, tasks

from ...storage import atomic_write_json
from ..panel import Panel, PanelMessage, build_view
from .render import (
    ORDER,
    PLATFORMS,
    THUMBNAIL_NAME,
    VIDEO_PLATFORMS,
    Row,
    build_announcement,
    group_clips,
    lead,
    render_panel,
    same_clip,
)
from .accounts import InstagramSource, TikTokSource, XSource
from .sources import DiscordSource, Item, Source, YouTubeSource, describe, new_http_client
from .tokens import TokenStore

if TYPE_CHECKING:
    from ..bot import HelperBot

LOGGER = logging.getLogger("market_digest_bot.helper.social")

LAYOUT_VERSION = 1
STALE_AFTER_POLLS = 3
KEEP_STATS_SECONDS = 30 * 86400
ANNOUNCE_MAX_AGE_SECONDS = 24 * 3600
ANNOUNCE_PER_POLL = 3
LATE_MATCH_SECONDS = 48 * 3600
SEEN_CAP = 200
THUMBNAIL_MAX_BYTES = 8 * 1024 * 1024
_SLACK_SECONDS = 30


def _item(raw: Any) -> Item | None:
    try:
        return Item(**raw) if isinstance(raw, dict) else None
    except TypeError:
        return None


def _key(item: Item) -> tuple[str, str]:
    return item.platform, item.id


@dataclass(slots=True)
class PlatformState:
    counts: list[tuple[str, int]] | None = None
    counts_at: float | None = None
    fetched_at: float | None = None
    profile: str | None = None
    items: list[Item] = field(default_factory=list)
    seeded: bool = False
    seen: list[str] = field(default_factory=list)


@dataclass(slots=True)
class Announcement:
    message_id: int
    posted: float
    items: list[Item]
    thumbnail: bool


@dataclass(slots=True)
class SocialState:
    channel_id: int | None = None
    message_id: int | None = None
    layout: int = 0
    platforms: dict[str, PlatformState] = field(default_factory=dict)
    # New videos waiting one poll before they are announced: (item, first seen).
    pending: list[tuple[Item, float]] = field(default_factory=list)
    announced: list[Announcement] = field(default_factory=list)

    def to_json(self) -> dict[str, Any]:
        return {
            "channel_id": self.channel_id,
            "message_id": self.message_id,
            "layout": self.layout,
            "platforms": {
                name: {**asdict(p), "items": [asdict(i) for i in p.items]} for name, p in self.platforms.items()
            },
            "pending": [{"item": asdict(item), "first_seen": seen} for item, seen in self.pending],
            "announced": [
                {"message_id": a.message_id, "posted": a.posted, "items": [asdict(i) for i in a.items],
                 "thumbnail": a.thumbnail}
                for a in self.announced
            ],
        }

    @classmethod
    def from_json(cls, raw: Any) -> SocialState:
        if not isinstance(raw, dict):
            return cls()

        def num(value: Any) -> float | None:
            return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None

        def whole(value: Any) -> int | None:
            return value if isinstance(value, int) and not isinstance(value, bool) else None

        state = cls(channel_id=whole(raw.get("channel_id")), message_id=whole(raw.get("message_id")),
                    layout=whole(raw.get("layout")) or 0)
        for name, data in (raw.get("platforms") or {}).items():
            if name not in PLATFORMS or not isinstance(data, dict):
                continue
            counts = data.get("counts")
            state.platforms[name] = PlatformState(
                counts=[(str(k), int(v)) for k, v in counts] if isinstance(counts, list) else None,
                counts_at=num(data.get("counts_at")),
                fetched_at=num(data.get("fetched_at")),
                profile=data.get("profile") if isinstance(data.get("profile"), str) else None,
                items=[i for i in map(_item, data.get("items") or []) if i is not None],
                seeded=data.get("seeded") is True,
                seen=[str(s) for s in data.get("seen") or []][-SEEN_CAP:],
            )
        for row in raw.get("pending") or []:
            if not isinstance(row, dict):
                continue
            item, seen = _item(row.get("item")), num(row.get("first_seen"))
            if item is not None and seen is not None:
                state.pending.append((item, seen))
        for row in raw.get("announced") or []:
            if not isinstance(row, dict) or whole(row.get("message_id")) is None or num(row.get("posted")) is None:
                continue
            items = [i for i in map(_item, row.get("items") or []) if i is not None]
            if items:
                state.announced.append(
                    Announcement(row["message_id"], float(row["posted"]), items, row.get("thumbnail") is True)
                )
        return state


class SocialPanelCog(commands.Cog):
    def __init__(
        self,
        bot: HelperBot,
        *,
        sources: list[Source] | None = None,
        http: httpx.AsyncClient | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        settings = bot.config.social
        if settings is None:
            raise ValueError("SocialPanelCog needs HELPER_SOCIAL_CHANNEL_ID")
        self.bot = bot
        self.settings = settings
        self.channel_id = settings.channel_id
        self.interval = settings.interval_seconds
        self.http = http or new_http_client()
        self._own_http = http is None
        self._sources = sources
        self.path: Path = bot.config.data_dir / "helper" / "social_panel.json"
        self.state = self._load()
        if self.state.channel_id != self.channel_id:
            self.state.channel_id, self.state.message_id, self.state.layout = self.channel_id, None, 0
        self._clock = clock
        self._lock = asyncio.Lock()
        self._errors: dict[str, str] = {}
        self._api_notes: dict[str, str] = {}
        self._notices: dict[str, str] = {}  # sign-in notes per platform, shown on the card and in the status
        self._tokens: TokenStore | None = None
        self._late: list[tuple[Announcement, Item]] = []
        self._last_edit = 0.0
        self.announce_error: str | None = None
        self.disabled: str | None = None
        self._message = PanelMessage(
            name="social panel", layout=LAYOUT_VERSION, channel_id=self.channel_id, logger=LOGGER,
            save=self._save, disable=self._disable,
        )
        for warning in settings.warnings:
            LOGGER.warning("Social panel setting ignored: %s", warning)
        self._update_loop.change_interval(seconds=self.interval)

    # --- Lifecycle --------------------------------------------------------

    async def cog_load(self) -> None:
        self._update_loop.start()

    async def cog_unload(self) -> None:
        self._update_loop.cancel()
        if self._own_http:
            await self.http.aclose()

    @tasks.loop(seconds=900)
    async def _update_loop(self) -> None:
        try:
            await self.tick()
        except Exception:  # noqa: BLE001 - an escaping exception stops the loop for good
            LOGGER.exception("Social panel update failed")

    @_update_loop.before_loop
    async def _before_update_loop(self) -> None:
        await self.bot.wait_until_ready()

    def _load(self) -> SocialState:
        try:
            return SocialState.from_json(json.loads(self.path.read_text(encoding="utf-8")))
        except FileNotFoundError:
            return SocialState()
        except (OSError, ValueError, TypeError, AttributeError):
            LOGGER.warning("Could not read %s; starting the social panel fresh", self.path)
            return SocialState()

    async def _save(self) -> None:
        try:
            await asyncio.to_thread(atomic_write_json, self.path, self.state.to_json())
        except OSError:
            LOGGER.warning("Could not save the social panel state %s", self.path)

    def _disable(self, reason: str) -> None:
        self.disabled = reason
        LOGGER.warning("Social panel off: %s", reason)

    def _channel(self) -> Any | None:
        channel = self.bot.get_channel(self.channel_id)
        if channel is None:
            self._disable(f"channel {self.channel_id} not found, or the bot can't see it")
            return None
        guild = getattr(channel, "guild", None)
        if guild is None or guild.id not in self.bot.config.guild_ids:
            self._disable(f"channel {self.channel_id} is not in a HELPER_GUILD_IDS server")
            return None
        return channel

    def sources(self, guild_id: int) -> list[Source]:
        if self._sources is None:
            built: list[Source] = []
            s, data = self.settings, self.bot.config.data_dir / "helper"
            if s.youtube_channel_id:
                built.append(YouTubeSource(self.http, s.youtube_channel_id, s.youtube_api_key))
            if s.tiktok_client_key or s.instagram_token or s.x_client_id:
                self._tokens = TokenStore(data / "social_tokens.json", clock=self._clock)
            if self._tokens and s.tiktok_client_key and s.tiktok_client_secret and s.tiktok_refresh_token:
                built.append(TikTokSource(self.http, self._tokens, s.tiktok_client_key, s.tiktok_client_secret,
                                          s.tiktok_refresh_token, clock=self._clock))
            if self._tokens and s.instagram_token:
                built.append(InstagramSource(self.http, self._tokens, s.instagram_token, clock=self._clock))
            if self._tokens and s.x_client_id and s.x_refresh_token:
                built.append(XSource(self.http, self._tokens, s.x_client_id, s.x_client_secret, s.x_refresh_token,
                                     data / "social_x.json", clock=self._clock))
            built.append(DiscordSource(self.bot, guild_id))
            self._sources = built
        return self._sources

    # --- One update -------------------------------------------------------

    async def tick(self) -> None:
        async with self._lock:
            if self.disabled:
                return
            channel = self._channel()
            if channel is None:
                return
            now = self._clock()
            sources = self.sources(channel.guild.id)
            await self._fetch(sources, now)
            await self._announce(now)
            panel = self.render(now, [s.platform for s in sources])
            if await self._message.publish(channel, build_view(panel), self.state, now):
                self._last_edit = now
            await self._save()

    async def _fetch(self, sources: list[Source], now: float) -> None:
        results = await asyncio.gather(*(s.fetch() for s in sources), return_exceptions=True)
        for source, result in zip(sources, results):
            name = source.platform
            if isinstance(result, BaseException) and not isinstance(result, Exception):
                raise result
            api_note = getattr(source, "api_error", None)
            if api_note != self._api_notes.get(name):
                if api_note:
                    LOGGER.warning("Social panel: %s API failed (%s); using its public feed", name, api_note)
                    self._api_notes[name] = api_note
                else:
                    self._api_notes.pop(name, None)
            notice = "needs a new sign-in" if getattr(source, "refused", None) else getattr(source, "notice", None)
            if notice:
                if notice != self._notices.get(name):
                    LOGGER.warning("Social panel: %s %s", name, notice)
                self._notices[name] = notice
            else:
                self._notices.pop(name, None)
            if isinstance(result, Exception):
                reason = describe(result)
                if reason != self._errors.get(name):
                    LOGGER.warning("Social panel: %s fetch failed (%s)", name, reason)
                self._errors[name] = reason
                continue
            if self._errors.pop(name, None):
                LOGGER.info("Social panel: %s answers again", name)
            platform = self.state.platforms.setdefault(name, PlatformState())
            platform.fetched_at = now
            if result.counts is not None:
                platform.counts, platform.counts_at = list(result.counts), now
            if result.profile_url:
                platform.profile = result.profile_url
            if result.items is not None:  # None: the source skipped its post list this time
                platform.items = list(result.items)
                self._note_new(platform, result.items, now)

    def _note_new(self, platform: PlatformState, items: tuple[Item, ...], now: float) -> None:
        if not platform.seeded:  # the first fetch of this platform: remember, announce nothing
            platform.seen = [item.id for item in items][-SEEN_CAP:]
            platform.seeded = True
            return
        seen = set(platform.seen)
        for item in sorted(items, key=lambda i: i.published):
            if item.id in seen:
                continue
            platform.seen.append(item.id)
            if self.settings.announce_channel_id is None:
                continue
            joined = self._matching_announcement(item, now)
            if joined is not None:
                self._late.append((joined, item))
            elif item.platform in VIDEO_PLATFORMS and now - item.published <= ANNOUNCE_MAX_AGE_SECONDS:
                self.state.pending.append((item, now))
        platform.seen = platform.seen[-SEEN_CAP:]

    def _matching_announcement(self, item: Item, now: float) -> Announcement | None:
        """A recent new-video message for the same clip that has no link for this platform yet."""
        for announcement in self.state.announced:
            if now - announcement.posted > LATE_MATCH_SECONDS:
                continue
            if all(m.platform != item.platform for m in announcement.items) and same_clip(lead(announcement.items), item):
                return announcement
        return None

    # --- New-video messages -------------------------------------------------

    async def _announce(self, now: float) -> None:
        late, self._late = self._late, []
        self.state.announced = [a for a in self.state.announced if now - a.posted <= LATE_MATCH_SECONDS]
        if self.settings.announce_channel_id is None:
            self.state.pending.clear()
            return
        channel = self.bot.get_channel(self.settings.announce_channel_id)
        if channel is None:
            self.announce_error = f"channel {self.settings.announce_channel_id} not found, or the bot can't see it"
            self._late = late + self._late  # tried again next poll
            self.state.pending =[(i, s) for i, s in self.state.pending if now - i.published <= ANNOUNCE_MAX_AGE_SECONDS]
            return
        self.announce_error = None
        for announcement, item in late:
            if all(m.platform != item.platform for m in announcement.items):
                announcement.items.append(item)
                await self._edit_announcement(channel, announcement)

        self.state.pending = [(i, s) for i, s in self.state.pending if now - i.published <= ANNOUNCE_MAX_AGE_SECONDS]
        due = {_key(item) for item, seen in self.state.pending if now - seen >= self.interval - _SLACK_SECONDS}
        if not due:
            return
        announced = {_key(i) for a in self.state.announced for i in a.items}
        x_posts = [i for i in self._items("x") if _key(i) not in announced]
        groups = group_clips([item for item, _ in self.state.pending] + x_posts)
        posted = 0
        for group in reversed(groups):  # oldest first, so the channel reads in order
            if not any(_key(item) in due for item in group):
                continue
            if posted >= ANNOUNCE_PER_POLL:
                break
            if not await self._post_announcement(channel, group, now):
                break
            posted += 1
            done = {_key(item) for item in group}
            self.state.pending = [(i, s) for i, s in self.state.pending if _key(i) not in done]

    async def _post_announcement(self, channel: Any, group: list[Item], now: float) -> bool:
        role = self.settings.announce_role_id
        picture = await self._thumbnail(lead(group))
        kwargs: dict[str, Any] = {
            "view": build_announcement(group, role_id=role, has_thumbnail=picture is not None),
            "allowed_mentions": discord.AllowedMentions(
                everyone=False, users=False, roles=[discord.Object(id=role)] if role else False
            ),
        }
        if picture is not None:
            kwargs["file"] = discord.File(io.BytesIO(picture), filename=THUMBNAIL_NAME)
        try:
            message = await channel.send(**kwargs)
        except discord.HTTPException as exc:
            self.announce_error = f"post failed: HTTP {exc.status}"
            LOGGER.warning("Could not post a new-video message: %s", exc)
            return False
        LOGGER.info("Announced a new video (%s)", ", ".join(PLATFORMS[i.platform][1] for i in group))
        self.state.announced.append(Announcement(message.id, now, list(group), picture is not None))
        return True

    async def _edit_announcement(self, channel: Any, announcement: Announcement) -> None:
        # The picture is the message's own attachment, referenced by name. If Discord refuses that reference
        # in an edit, the link is still added and the picture left out.
        for picture in (True, False) if announcement.thumbnail else (False,):
            view = build_announcement(announcement.items, role_id=self.settings.announce_role_id, has_thumbnail=picture)
            try:
                await channel.get_partial_message(announcement.message_id).edit(view=view)
                return
            except discord.HTTPException as exc:
                if picture and exc.status == 400:
                    LOGGER.warning("Discord refused the picture in an edit of message %s; editing without it",
                                   announcement.message_id)
                    continue
                LOGGER.warning("Could not add a link to new-video message %s: %s", announcement.message_id, exc)
                return

    async def _thumbnail(self, item: Item) -> bytes | None:
        if not item.thumbnail:
            return None
        try:
            response = await self.http.get(item.thumbnail)
            response.raise_for_status()
        except httpx.HTTPError as exc:
            LOGGER.info("No picture for the new-video message (%s)", describe(exc))
            return None
        if not response.headers.get("content-type", "").startswith("image/") or len(response.content) > THUMBNAIL_MAX_BYTES:
            return None
        return response.content

    # --- The card -----------------------------------------------------------

    def _items(self, platform: str) -> list[Item]:
        state = self.state.platforms.get(platform)
        return list(state.items) if state else []

    def render(self, now: float, platforms: list[str]) -> Panel:
        rows, items, profiles = [], [], {}
        stale_after = STALE_AFTER_POLLS * self.interval
        for name in (p for p in ORDER if p in platforms):
            state = self.state.platforms.get(name)
            if state is None or state.fetched_at is None:
                rows.append(Row(name, None))
                continue
            fresh_counts = state.counts is not None and state.counts_at is not None \
                and now - state.counts_at <= KEEP_STATS_SECONDS
            counts = tuple(state.counts) if fresh_counts else ()
            since = state.counts_at if fresh_counts else state.fetched_at
            rows.append(Row(name, counts, since if since is not None and now - since > stale_after else None,
                            self._notices.get(name)))
            items.extend(state.items)
            if state.profile:
                profiles[name] = state.profile
        return render_panel(self.settings.title, rows, items, profiles, now)

    # --- Commands and status --------------------------------------------------

    def status_line(self) -> str:
        if self.disabled:
            return f"off: {self.disabled}"
        parts = [f"<#{self.channel_id}>"]
        if self._last_edit:
            parts.append(f"updated <t:{int(self._last_edit)}:R>")
        for source in self._sources or []:
            name = PLATFORMS[source.platform][1]
            if source.platform in self._errors:
                parts.append(f"{name} failing: {self._errors[source.platform]}")
            elif source.platform in self._api_notes:
                parts.append(f"{name} API failing ({self._api_notes[source.platform]}), using the feed")
            elif isinstance(source, YouTubeSource) and not source.api_key:
                parts.append(f"{name} without an API key (no channel numbers)")
            if source.platform in self._notices and source.platform not in self._errors:
                parts.append(f"{name} {self._notices[source.platform]}")
        if self._tokens is not None and self._tokens.save_error:
            parts.append(self._tokens.save_error)
        if self.settings.announce_channel_id is None:
            parts.append("new-video messages off")
        else:
            parts.append(f"new videos in <#{self.settings.announce_channel_id}>")
        if self.announce_error:
            parts.append(f"new-video messages: {self.announce_error}")
        if self._message.error:
            parts.append(f"Discord {self._message.error}")
        parts.extend(f"ignored: {warning}" for warning in self.settings.warnings)
        return ", ".join(parts)

    @app_commands.command(
        name="social_panel_repost", description="Post the social media panel again and refresh it now (owner only)."
    )
    @app_commands.guild_only()
    async def social_panel_repost(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.bot.config.owner_id:
            await interaction.response.send_message(f"Only {self.bot.owner_name} can use this.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with self._lock:
            self.disabled = None  # retry after the owner fixed permissions or the channel
            channel = self._channel()
            if channel is not None and self.state.message_id is not None:
                try:
                    await channel.get_partial_message(self.state.message_id).delete()
                except discord.NotFound:
                    pass
                except discord.HTTPException as exc:
                    LOGGER.warning("Could not delete the old social panel: %s", exc)
            self.state.message_id = None
        await self.tick()
        if self.disabled or self.state.message_id is None:
            text = f"Couldn't post the panel: {self.disabled or self._message.error or 'see the bot logs'}."
        else:
            text = f"Posted in <#{self.channel_id}>."
        await interaction.followup.send(text, ephemeral=True)
