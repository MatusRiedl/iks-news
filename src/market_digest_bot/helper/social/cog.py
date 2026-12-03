"""Social media panel: one message in a read-only channel with each account's numbers and the latest
YouTube videos, and optionally a second message in another channel that always shows the newest YouTube
video. Both are edited every HELPER_SOCIAL_INTERVAL_SECONDS; an edit sends nobody a notification.

- A platform appears when its settings are complete (see helper/config.py). Its row keeps the last good
  numbers when a fetch fails and says how old they are after STALE_AFTER_POLLS failed polls.
- Videos come from YouTube only; TikTok, Instagram and X give profile numbers and a link.
- Stats are overwritten every poll and dropped after KEEP_STATS_SECONDS (YouTube API policy).
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import TYPE_CHECKING, Any

import discord
import httpx
from discord import app_commands
from discord.ext import commands, tasks

from ...storage import atomic_write_json
from ..panel import Panel, PanelMessage, build_view
from .accounts import InstagramSource, TikTokSource, XSource
from .render import ORDER, PLATFORMS, Row, newest_first, render_newest, render_panel
from .sources import DiscordSource, Item, Source, YouTubeSource, describe, new_http_client
from .tokens import TokenStore

if TYPE_CHECKING:
    from ..bot import HelperBot

LOGGER = logging.getLogger("market_digest_bot.helper.social")

LAYOUT_VERSION = 1
VIDEO_LAYOUT_VERSION = 1
STALE_AFTER_POLLS = 3
KEEP_STATS_SECONDS = 30 * 86400
_ITEM_FIELDS = frozenset(f.name for f in fields(Item))


def _item(raw: Any) -> Item | None:
    if not isinstance(raw, dict):
        return None
    try:
        return Item(**{k: v for k, v in raw.items() if k in _ITEM_FIELDS})
    except TypeError:
        return None


def _whole(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


@dataclass(slots=True)
class PlatformState:
    counts: list[tuple[str, int]] | None = None
    counts_at: float | None = None
    fetched_at: float | None = None
    profile: str | None = None
    items: list[Item] = field(default_factory=list)


@dataclass(slots=True)
class Slot:
    """The saved message of the newest-video panel."""

    channel_id: int | None = None
    message_id: int | None = None
    layout: int = 0


@dataclass(slots=True)
class SocialState:
    channel_id: int | None = None
    message_id: int | None = None
    layout: int = 0
    video: Slot = field(default_factory=Slot)
    platforms: dict[str, PlatformState] = field(default_factory=dict)

    def to_json(self) -> dict[str, Any]:
        return {
            "channel_id": self.channel_id,
            "message_id": self.message_id,
            "layout": self.layout,
            "video": asdict(self.video),
            "platforms": {
                name: {**asdict(p), "items": [asdict(i) for i in p.items]} for name, p in self.platforms.items()
            },
        }

    @classmethod
    def from_json(cls, raw: Any) -> SocialState:
        if not isinstance(raw, dict):
            return cls()

        def num(value: Any) -> float | None:
            return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None

        video = raw.get("video") if isinstance(raw.get("video"), dict) else {}
        state = cls(
            channel_id=_whole(raw.get("channel_id")), message_id=_whole(raw.get("message_id")),
            layout=_whole(raw.get("layout")) or 0,
            video=Slot(_whole(video.get("channel_id")), _whole(video.get("message_id")),
                       _whole(video.get("layout")) or 0),
        )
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
        self.video_channel_id = settings.video_channel_id
        self.interval = settings.interval_seconds
        self.http = http or new_http_client()
        self._own_http = http is None
        self._sources = sources
        self.path: Path = bot.config.data_dir / "helper" / "social_panel.json"
        self.state = self._load()
        if self.state.channel_id != self.channel_id:
            self.state.channel_id, self.state.message_id, self.state.layout = self.channel_id, None, 0
        if self.state.video.channel_id != self.video_channel_id:
            self.state.video = Slot(self.video_channel_id)
        self._clock = clock
        self._lock = asyncio.Lock()
        self._errors: dict[str, str] = {}
        self._api_notes: dict[str, str] = {}
        self._notices: dict[str, str] = {}  # sign-in notes per platform, shown on the card and in the status
        self._tokens: TokenStore | None = None
        self._last_edit = 0.0
        self.disabled: str | None = None
        self.video_off: str | None = None  # a permission problem in the video channel; the card goes on
        self.video_error: str | None = None
        self._message = PanelMessage(
            name="social panel", layout=LAYOUT_VERSION, channel_id=self.channel_id, logger=LOGGER,
            save=self._save, disable=self._disable,
        )
        self._video = None if self.video_channel_id is None else PanelMessage(
            name="newest-video message", layout=VIDEO_LAYOUT_VERSION, channel_id=self.video_channel_id,
            logger=LOGGER, save=self._save, disable=self._disable_video,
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

    def _disable_video(self, reason: str) -> None:
        self.video_off = reason
        LOGGER.warning("Newest-video message off: %s", reason)

    def _guild_channel(self, channel_id: int) -> tuple[Any | None, str | None]:
        channel = self.bot.get_channel(channel_id)
        if channel is None:
            return None, f"channel {channel_id} not found, or the bot can't see it"
        guild = getattr(channel, "guild", None)
        if guild is None or guild.id not in self.bot.config.guild_ids:
            return None, f"channel {channel_id} is not in a HELPER_GUILD_IDS server"
        return channel, None

    def _channel(self) -> Any | None:
        channel, problem = self._guild_channel(self.channel_id)
        if problem:
            self._disable(problem)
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
            panel = self.render(now, [s.platform for s in sources])
            if await self._message.publish(channel, build_view(panel), self.state, now):
                self._last_edit = now
            await self._publish_newest(now)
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
            platform.items = list(result.items)

    # --- The newest-video message ---------------------------------------------

    async def _publish_newest(self, now: float) -> None:
        youtube = self.state.platforms.get("youtube")
        if self._video is None or self.video_off or youtube is None or youtube.fetched_at is None:
            return  # nothing to show before YouTube has answered once
        channel, self.video_error = self._guild_channel(self._video.channel_id)
        if channel is None:
            return
        newest = next(iter(newest_first(youtube.items)), None)
        await self._video.publish(channel, build_view(render_newest(newest, now)), self.state.video, now)

    # --- The card -----------------------------------------------------------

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
        if self._video is None:
            parts.append("newest-video message off")
        elif not self.settings.youtube_channel_id:
            parts.append("newest-video message needs HELPER_YOUTUBE_CHANNEL_ID")
        else:
            parts.append(f"newest video in <#{self._video.channel_id}>")
            if self.video_off or self.video_error:
                parts.append(f"newest-video message: {self.video_off or self.video_error}")
            elif self._video.error:
                parts.append(f"newest-video message {self._video.error}")
        if self._message.error:
            parts.append(f"Discord {self._message.error}")
        parts.extend(f"ignored: {warning}" for warning in self.settings.warnings)
        return ", ".join(parts)

    async def _delete(self, channel_id: int, message_id: int | None, name: str) -> None:
        channel = self.bot.get_channel(channel_id)
        if channel is None or message_id is None:
            return
        try:
            await channel.get_partial_message(message_id).delete()
        except discord.NotFound:
            pass
        except discord.HTTPException as exc:
            LOGGER.warning("Could not delete the old %s: %s", name, exc)

    @app_commands.command(
        name="social_panel_repost",
        description="Post the social media panel (and the newest-video message) again and refresh now (owner only).",
    )
    @app_commands.guild_only()
    async def social_panel_repost(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.bot.config.owner_id:
            await interaction.response.send_message(f"Only {self.bot.owner_name} can use this.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with self._lock:
            self.disabled = self.video_off = None  # retry after the owner fixed permissions or the channel
            if self._channel() is not None:
                await self._delete(self.channel_id, self.state.message_id, "social panel")
            self.state.message_id = None
            if self._video is not None:
                await self._delete(self._video.channel_id, self.state.video.message_id, "newest-video message")
                self.state.video.message_id = None
        await self.tick()
        if self.disabled or self.state.message_id is None:
            text = f"Couldn't post the panel: {self.disabled or self._message.error or 'see the bot logs'}."
        else:
            text = f"Posted in <#{self.channel_id}>."
            if self._video is not None and self.state.video.message_id is not None:
                text += f" Newest video in <#{self._video.channel_id}>."
            elif self._video is not None:
                problem = self.video_off or self.video_error or self._video.error or "no YouTube videos read yet"
                text += f" The newest-video message wasn't posted: {problem}."
        await interaction.followup.send(text, ephemeral=True)
