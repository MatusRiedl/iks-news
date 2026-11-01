from __future__ import annotations

import asyncio
import logging
import os
import random
import re
import time
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import sys

import discord
from discord import app_commands
from discord.ext import commands, tasks

import httpx

from . import ai_processor
from .config import AppConfig, FIXED_NEWS_TIMEZONE
from .digest import build_digest_messages, format_model_context, resolve_digest_mode
from .models import DigestData, GuildSettings, SubredditFeed
from .news_fetcher import build_live_digest
from . import proactive_log
from . import meme_log
from .meme_fetcher import fetch_subreddit_posts
from .subreddit_sources import SOURCES
from .storage import SettingsStore
from .f1_schedule import F1ScheduleClient
from . import f1_runner
from . import channel_context as _channel_context
from .context_refresh import ContextRefreshMixin

# Make iksAI importable from the project root
_PROJECT_ROOT = Path(__file__).parent.parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from iksAI.chat_handler import (  # noqa: E402
    classify_agreement_reaction,
    configure_fallback as configure_chat_fallback,
    get_ai_response,
    get_proactive_response,
    strip_mention,
)

LOGGER = logging.getLogger("market_digest_bot")
SCHEDULE_GRACE_PERIOD = timedelta(minutes=5)
PROACTIVE_MAX_AGE_MINUTES = int(os.getenv("PROACTIVE_MAX_AGE_MINUTES", "90"))
PROACTIVE_FAILURE_ALERT_THRESHOLD = int(os.getenv("PROACTIVE_FAILURE_ALERT_THRESHOLD", "3"))
RECENT_DIGEST_WINDOW = timedelta(seconds=90)
DIGEST_CONTEXT_TTL = timedelta(minutes=int(os.getenv("DIGEST_CONTEXT_TTL_MINUTES", "30")))
# Proactive cadence. Env-tunable so it can be adjusted without a redeploy.
PROACTIVE_WEEKDAY_MIN_MINUTES = float(os.getenv("PROACTIVE_WEEKDAY_MIN_MINUTES", "90"))
PROACTIVE_WEEKDAY_MAX_MINUTES = float(os.getenv("PROACTIVE_WEEKDAY_MAX_MINUTES", "240"))
PROACTIVE_WEEKEND_MIN_MINUTES = float(os.getenv("PROACTIVE_WEEKEND_MIN_MINUTES", "240"))
PROACTIVE_WEEKEND_MAX_MINUTES = float(os.getenv("PROACTIVE_WEEKEND_MAX_MINUTES", "480"))
PROACTIVE_MAX_POSTS_PER_DAY = int(os.getenv("PROACTIVE_MAX_POSTS_PER_DAY", "6"))
SKIP_REPLY_EMOJI_NAME = "shiner"
SKIP_REPLY_EMOJI_FALLBACK = ":shiner:"


class MarketDigestBot(ContextRefreshMixin, commands.Bot):
    def __init__(self, config: AppConfig) -> None:
        intents = discord.Intents.default()
        intents.message_content = True
        # AI chat and Reddit titles are untrusted text; never let them ping
        # @everyone, @here or roles.
        super().__init__(
            command_prefix="!",
            intents=intents,
            allowed_mentions=discord.AllowedMentions(everyone=False, roles=False, users=True, replied_user=True),
        )
        self.config = config
        self.schedule_timezone = ZoneInfo(FIXED_NEWS_TIMEZONE)
        self.store = SettingsStore(
            path=config.data_dir / "guild_settings.json",
            default_timezone=FIXED_NEWS_TIMEZONE,
            default_post_time=config.default_post_time,
            default_language=config.default_language,
        )
        self._posting_guild_ids: set[int] = set()
        self._recent_digest_posts: dict[int, datetime] = {}
        self._proactive_guild_ids: set[int] = set()
        self._proactive_failures: defaultdict[int, int] = defaultdict(int)
        # guild_id -> (built_at, rendered market-data block) for chat grounding
        self._digest_context: dict[int, tuple[datetime, str]] = {}
        self._feed_run_keys: set[tuple[int, int]] = set()
        self._started_at = datetime.now(UTC)
        self._feed_semaphore = asyncio.Semaphore(1)
        self.f1_schedule_client = F1ScheduleClient(config.data_dir / "f1_schedule_cache.json")
        self._f1_lock = asyncio.Lock()
        # The event loop keeps only weak references to tasks; hold them here.
        self._bg_tasks: set[asyncio.Task] = set()

    def _spawn(self, coro) -> None:
        task = self.loop.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def setup_hook(self) -> None:
        ai_processor.configure(
            ollama_base_url=self.config.ollama_base_url,
            ollama_model=self.config.ollama_model,
            ollama_timeout_seconds=self.config.ollama_timeout_seconds,
            ollama_keep_alive=self.config.ollama_keep_alive,
            ollama_num_ctx=self.config.ollama_num_ctx,
            gemini_api_key=self.config.gemini_api_key,
            groq_api_key=self.config.groq_api_key,
            openai_nano_api_key=self.config.openai_nano_api_key,
            openrouter_api_key=self.config.openrouter_api_key,
            anthropic_api_key=self.config.anthropic_api_key,
        )
        # Chat and proactive posting used to run on OpenAI alone, so a lapsed
        # balance silently took both down. Give them a secondary provider.
        configure_chat_fallback(groq_api_key=self.config.groq_api_key)
        LOGGER.info("AI provider chain: %s", ai_processor.describe_provider_chain())
        await self.store.load()
        await self.add_cog(DigestAdminCog(self))
        await self.add_cog(MemeCog(self))
        await self.add_cog(SubredditCog(self))
        await self.add_cog(F1Cog(self))

        synced = await self.tree.sync()
        LOGGER.info("Synced %s global slash commands", len(synced))

        if self.config.test_guild_id:
            guild = discord.Object(id=self.config.test_guild_id)
            self.tree.clear_commands(guild=guild)
            self.tree.copy_global_to(guild=guild)
            guild_synced = await self.tree.sync(guild=guild)
            LOGGER.info(
                "Synced %s slash commands to test guild %s for faster development updates",
                len(guild_synced),
                self.config.test_guild_id,
            )

        self.scheduler.start()
        self._context_update_task.start()

    async def close(self) -> None:
        if self.scheduler.is_running():
            self.scheduler.cancel()
        if self._context_update_task.is_running():
            self._context_update_task.cancel()
        await super().close()

    async def on_ready(self) -> None:
        LOGGER.info(
            "Logged in as %s (%s) across %s guild(s)",
            self.user,
            getattr(self.user, "id", "unknown"),
            len(self.guilds),
        )

    async def on_message(self, message: discord.Message) -> None:
        if message.author == self.user:
            return
        if self.user is None or self.user not in message.mentions:
            return

        user_text = strip_mention(message.content, self.user.id)
        if not user_text:
            await self._add_skip_reaction(message)
            return

        setting = await self.store.get(message.guild.id if message.guild else 0)
        if message.channel.id in setting.muted_channel_ids:
            return

        if not self.config.openai_mini_api_key:
            await message.reply("Chat nie je nakonfigurovaný (chýba OPENAI_MINI_API_KEY). 🔧")
            return

        mentioned_users = [
            {
                "id": str(member.id),
                "display_name": member.display_name,
                "username": member.name,
                "nickname": member.nick or "",
            }
            for member in message.mentions
            if member != self.user
        ]

        # Fetch last 30 messages for conversation context
        history: list[dict[str, str]] = []
        async for msg in message.channel.history(limit=30, before=message):
            role = "assistant" if msg.author == self.user else "user"
            content = re.sub(r"<@!?\d+>", "", msg.content).strip()
            if content:
                history.append(
                    {
                        "role": role,
                        "author": msg.author.display_name,
                        "author_id": str(msg.author.id),
                        "timestamp": msg.created_at.strftime("%H:%M"),
                        "content": content,
                    }
                )
        history.reverse()

        async with message.channel.typing():
            channel_context_str: str | None = None
            digest_text: str | None = None
            if message.guild:
                digest_text = await self.get_digest_context(await self.store.get(message.guild.id))
                current_ctx = _channel_context.load_context(self.config.data_dir, message.channel.id)
                other_channels: dict[str, _channel_context.ContextSummary] = {}
                for ch in message.guild.text_channels:
                    if ch.id == message.channel.id:
                        continue
                    other_ctx = _channel_context.load_context(self.config.data_dir, ch.id)
                    if any([other_ctx.daily_summaries, other_ctx.weekly_summaries, other_ctx.monthly_summaries]):
                        other_channels[ch.name] = other_ctx
                channel_context_str = _channel_context.format_cross_channel_block(
                    current_channel_name=getattr(message.channel, "name", str(message.channel.id)),
                    current_summary=current_ctx,
                    other_channels=other_channels,
                )
            try:
                reply = await get_ai_response(
                    user_text,
                    channel_history=history,
                    digest_text=digest_text,
                    mentioned_users=mentioned_users,
                    channel_context=channel_context_str,
                    api_key=self.config.openai_mini_api_key,
                )
            except Exception:
                LOGGER.exception("Chat AI request failed")
                reply = "Niečo sa pokazilo, skús znova. 🔧"

        if reply is None:
            await self._add_skip_reaction(message)
            return

        await message.reply(reply)
        await self._react_to_agreement_if_applicable(reply, target_message=message)

    async def _add_skip_reaction(self, message: discord.Message) -> None:
        emoji: discord.Emoji | None = None
        for e in getattr(message.guild, "emojis", []):
            if e.name.lower() == SKIP_REPLY_EMOJI_NAME:
                emoji = e
                break
        if emoji is None:
            for e in self.emojis:
                if e.name.lower() == SKIP_REPLY_EMOJI_NAME:
                    emoji = e
                    break
        if emoji is None:
            return
        try:
            await message.add_reaction(emoji)
        except (discord.Forbidden, discord.HTTPException):
            LOGGER.debug("Could not add skip reaction to message %s", message.id)

    async def _react_to_agreement_if_applicable(
        self,
        reply: str,
        *,
        target_message: discord.Message | None,
    ) -> None:
        emoji = classify_agreement_reaction(reply)
        if emoji is None:
            return

        if emoji == "shiner":
            emoji = _skip_reply_emoji(target_message.guild if target_message else None, self.emojis)

        target = await self._resolve_reaction_target(target_message)
        if target is None or target.author.bot:
            return

        try:
            await target.add_reaction(emoji)
        except (discord.Forbidden, discord.HTTPException):
            LOGGER.debug(
                "Could not add agreement reaction %s in guild %s channel %s message %s",
                emoji,
                getattr(target_message.guild if target_message else None, "id", "unknown"),
                getattr(target_message.channel if target_message else None, "id", "unknown"),
                getattr(target, "id", "unknown"),
            )

    async def _resolve_reaction_target(self, message: discord.Message | None) -> discord.Message | None:
        if message is None:
            return None

        reference = message.reference
        if reference is None:
            return message

        resolved = reference.resolved
        if isinstance(resolved, discord.Message):
            return resolved

        if reference.message_id is None:
            return message

        try:
            fetched = await message.channel.fetch_message(reference.message_id)
        except (discord.Forbidden, discord.NotFound, discord.HTTPException):
            return message

        if isinstance(fetched, discord.Message):
            return fetched
        return message

    @tasks.loop(minutes=1)
    async def scheduler(self) -> None:
        local_now = datetime.now(UTC).astimezone(self.schedule_timezone)
        settings = await self.store.list_all()

        for setting in settings:
            if setting.channel_id is None or setting.paused:
                continue

            try:
                due_times = _find_due_post_times(
                    local_now=local_now,
                    scheduled_times=setting.post_times,
                    last_posted_slots=setting.last_posted_slots,
                    grace_period=SCHEDULE_GRACE_PERIOD,
                )
            except ValueError:
                LOGGER.warning("Skipping guild %s because its schedule is invalid.", setting.guild_id)
                continue
            if not due_times:
                continue

            due_times = _filter_weekend_slots(
                local_now.weekday(),
                setting.post_times,
                due_times,
            )
            if not due_times:
                LOGGER.debug(
                    "Skipping weekend slot for guild %s (weekday=%s)",
                    setting.guild_id,
                    local_now.weekday(),
                )
                continue

            skip_reason = self._claim_digest_post(setting.guild_id)
            if skip_reason is not None:
                LOGGER.info(
                    "Skipping scheduled digest for guild %s: %s",
                    setting.guild_id,
                    skip_reason,
                )
                continue

            posted = False
            try:
                for scheduled_time in due_times:
                    await self.post_digest_for_setting(
                        setting,
                        target_timezone=self.schedule_timezone,
                        schedule_slot=scheduled_time,
                    )
                    posted = True
            except Exception:  # noqa: BLE001
                LOGGER.exception("Scheduled digest run failed for guild %s", setting.guild_id)
            finally:
                self._release_digest_post(setting.guild_id, posted=posted)

        for setting in settings:
            if not setting.proactive_enabled or setting.proactive_channel_id is None:
                continue
            if setting.guild_id in self._proactive_guild_ids:
                continue
            self._proactive_guild_ids.add(setting.guild_id)
            self._spawn(self._run_proactive(setting, local_now))

        for setting in settings:
            for feed in setting.subreddit_feeds:
                if not feed.enabled:
                    continue
                key = (setting.guild_id, feed.channel_id)
                if key in self._feed_run_keys:
                    continue
                self._feed_run_keys.add(key)
                self._spawn(self._run_feed(setting, feed, local_now))

        if self.config.f1_enabled_global and any(s.f1_enabled and s.f1_channel_id for s in settings):
            self._spawn(self._run_f1_dispatch(settings))

    async def _run_f1_dispatch(self, settings: list[GuildSettings]) -> None:
        if self._f1_lock.locked():
            return
        async with self._f1_lock:
            try:
                await f1_runner.run_due_f1_events(
                    now=datetime.now(UTC),
                    guild_settings=settings,
                    schedule_client=self.f1_schedule_client,
                    poster=self._post_f1_message,
                    mark_posted=self.store.mark_f1_posted,
                )
            except Exception:
                LOGGER.exception("F1 scheduler tick failed")

    async def _post_f1_message(self, channel_id: int, content: str) -> None:
        channel = self.get_channel(channel_id)
        if channel is None:
            try:
                channel = await self.fetch_channel(channel_id)
            except (discord.NotFound, discord.Forbidden):
                LOGGER.warning("F1 post: channel %s unavailable", channel_id)
                return
        try:
            await channel.send(content)
        except (discord.Forbidden, discord.HTTPException):
            LOGGER.exception("F1 post to channel %s failed", channel_id)

    @scheduler.before_loop
    async def before_scheduler(self) -> None:
        await self.wait_until_ready()

    def _context_api_key(self) -> str | None:
        return self.config.openai_nano_api_key

    async def _context_channel_ids(self) -> set[int]:
        active = self._channels_with_context()
        for setting in await self.store.list_all():
            if setting.proactive_channel_id:
                active.add(setting.proactive_channel_id)
        return active

    async def post_digest_for_setting(
        self,
        setting: GuildSettings,
        *,
        target_timezone: ZoneInfo | None = None,
        target_channel: discord.abc.Messageable | None = None,
        schedule_slot: str | None = None,
        record_post: bool = True,
    ) -> None:
        timezone = target_timezone or self.schedule_timezone
        local_now = datetime.now(UTC).astimezone(timezone)
        target_date = local_now.date()

        channel = target_channel
        if channel is None:
            channel = self.get_channel(setting.channel_id or 0)
            if channel is None and setting.channel_id is not None:
                channel = await self.fetch_channel(setting.channel_id)

        if channel is None:
            raise RuntimeError("Could not resolve the configured Discord channel.")

        digest_mode = resolve_digest_mode(
            schedule_slot,
            setting.post_times,
            weekday=local_now.weekday(),
        )

        digest = await build_live_digest(
            target_date=target_date,
            language=setting.language,
            target_timezone=timezone,
            digest_mode=digest_mode,
            data_dir=self.config.data_dir,
        )
        self._cache_digest_context(setting, digest)

        messages = build_digest_messages(
            digest,
            language=setting.language,
            digest_mode=digest_mode,
        )
        for message in messages:
            await channel.send(message)

        if record_post and schedule_slot is not None:
            await self.store.mark_posted(setting.guild_id, schedule_slot, target_date.isoformat())

    async def get_digest_context(self, setting: GuildSettings) -> str | None:
        """Return today's market data as a plain-text block for the chat prompt.

        Chat and proactive posting were passing `digest_text=None`, so the model
        had no market data whatsoever and answered finance questions from its
        priors. This supplies the numbers it is allowed to quote.

        Served from cache when fresh. On a miss it builds a *compact* digest,
        which fetches indexes and movers without running the AI curation pass,
        so grounding a reply stays cheap enough to do on every message.
        """
        cached = self._digest_context.get(setting.guild_id)
        now = datetime.now(UTC)
        if cached is not None and now - cached[0] < DIGEST_CONTEXT_TTL:
            return cached[1]

        timezone = ZoneInfo(setting.timezone or FIXED_NEWS_TIMEZONE)
        try:
            digest = await build_live_digest(
                target_date=now.astimezone(timezone).date(),
                language=setting.language,
                target_timezone=timezone,
                digest_mode="compact",
            )
        except Exception:
            LOGGER.exception("Could not build digest context for guild %s", setting.guild_id)
            return cached[1] if cached is not None else None

        block = format_model_context(digest, timezone_key=timezone.key)
        self._digest_context[setting.guild_id] = (now, block)
        return block

    def _cache_digest_context(self, setting: GuildSettings, digest: DigestData) -> None:
        """Reuse the full scheduled digest as chat grounding; it beats the compact one."""
        timezone_key = setting.timezone or FIXED_NEWS_TIMEZONE
        self._digest_context[setting.guild_id] = (
            datetime.now(UTC),
            format_model_context(digest, timezone_key=timezone_key),
        )

    def _claim_digest_post(self, guild_id: int) -> str | None:
        block_reason = _digest_post_block_reason(
            guild_id=guild_id,
            active_posts=self._posting_guild_ids,
            recent_posts=self._recent_digest_posts,
            now=datetime.now(UTC),
            recent_window=RECENT_DIGEST_WINDOW,
        )
        if block_reason is not None:
            return block_reason

        self._posting_guild_ids.add(guild_id)
        return None

    def _release_digest_post(self, guild_id: int, *, posted: bool) -> None:
        self._posting_guild_ids.discard(guild_id)
        if posted:
            self._recent_digest_posts[guild_id] = datetime.now(UTC)

    async def _run_proactive(self, setting: GuildSettings, local_now: datetime) -> None:
        try:
            await self._maybe_fire_proactive(setting, local_now)
        except Exception:  # noqa: BLE001
            # A silent log line here is how an exhausted API balance hid a
            # months-long outage. Escalate once the failures stop looking
            # transient so the next one is noticed.
            self._proactive_failures[setting.guild_id] += 1
            failures = self._proactive_failures[setting.guild_id]
            LOGGER.exception(
                "Proactive AI run failed for guild %s (consecutive failures: %s)",
                setting.guild_id,
                failures,
            )
            if failures == PROACTIVE_FAILURE_ALERT_THRESHOLD:
                LOGGER.critical(
                    "Proactive AI has failed %s times in a row for guild %s. "
                    "Chat and proactive posting are effectively down; check the "
                    "provider credentials and account balance.",
                    failures,
                    setting.guild_id,
                )
        else:
            self._proactive_failures[setting.guild_id] = 0
        finally:
            self._proactive_guild_ids.discard(setting.guild_id)

    async def _maybe_fire_proactive(self, setting: GuildSettings, local_now: datetime) -> None:
        is_weekend = local_now.weekday() >= 5

        if setting.next_proactive_fire is None:
            next_fire = _schedule_next_proactive(local_now, is_weekend=is_weekend)
            await self.store.set_proactive_next_fire(setting.guild_id, next_fire.isoformat())
            return

        next_fire = datetime.fromisoformat(setting.next_proactive_fire)
        if local_now < next_fire:
            return

        if _in_proactive_blackout(local_now):
            wake = local_now.replace(hour=7, minute=0, second=0, microsecond=0)
            if wake <= local_now:
                wake += timedelta(days=1)
            next_fire = _schedule_next_proactive(wake, is_weekend=wake.weekday() >= 5)
            await self.store.set_proactive_next_fire(setting.guild_id, next_fire.isoformat())
            return

        # Schedule next fire before the API call so a crash doesn't stall the timer
        next_fire = _schedule_next_proactive(local_now, is_weekend=is_weekend)
        await self.store.set_proactive_next_fire(setting.guild_id, next_fire.isoformat())

        if not self.config.openai_mini_api_key:
            return

        # Hard ceiling on posts per local day. The random interval bounds the gap
        # between attempts, not the total, so a long active day could still turn
        # into a wall of unprompted opinions.
        log_dir = self.config.data_dir / "proactive_log"
        day_start = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
        posts_today = proactive_log.count_since(
            log_dir, setting.proactive_channel_id, day_start.astimezone(UTC)
        )
        if posts_today >= PROACTIVE_MAX_POSTS_PER_DAY:
            LOGGER.info(
                "Proactive daily cap reached for guild %s (%s posts), skipping until tomorrow",
                setting.guild_id,
                posts_today,
            )
            return

        channel = self.get_channel(setting.proactive_channel_id)
        if channel is None:
            try:
                channel = await self.fetch_channel(setting.proactive_channel_id)
            except discord.NotFound:
                LOGGER.warning(
                    "Proactive channel %s not found for guild %s",
                    setting.proactive_channel_id,
                    setting.guild_id,
                )
                return

        recent: list[dict[str, str]] = []
        reaction_target: discord.Message | None = None
        proactive_cutoff = datetime.now(UTC) - timedelta(minutes=PROACTIVE_MAX_AGE_MINUTES)
        async for msg in channel.history(limit=30):
            if msg.author.bot and msg.author != self.user:
                continue
            if msg.created_at < proactive_cutoff:
                continue
            content = re.sub(r"<@!?\d+>", "", msg.content).strip()
            if content:
                if reaction_target is None:
                    reaction_target = msg
                recent.append({
                    "role": "assistant" if msg.author == self.user else "user",
                    "author": msg.author.display_name,
                    "author_id": str(msg.author.id),
                    "timestamp": msg.created_at.strftime("%H:%M"),
                    "content": content,
                })
        recent.reverse()

        if not recent:
            return

        prior_statements = proactive_log.load_recent(log_dir, setting.proactive_channel_id)

        ctx = _channel_context.load_context(self.config.data_dir, setting.proactive_channel_id)
        channel_context_str = _channel_context.format_context_block(ctx)

        reply = await get_proactive_response(
            recent,
            digest_text=await self.get_digest_context(setting),
            prior_bot_statements=prior_statements or None,
            channel_context=channel_context_str,
            api_key=self.config.openai_mini_api_key,
        )

        if reply is not None:
            await channel.send(reply)
            proactive_log.append(log_dir, setting.proactive_channel_id, reply)
            await self._react_to_agreement_if_applicable(reply, target_message=reaction_target)
            LOGGER.info(
                "Proactive AI posted in guild %s (next fire: %s)",
                setting.guild_id,
                next_fire.isoformat(),
            )
        else:
            LOGGER.info(
                "Proactive AI skipped in guild %s (next fire: %s)",
                setting.guild_id,
                next_fire.isoformat(),
            )


    async def _run_feed(self, setting: GuildSettings, feed: SubredditFeed, local_now: datetime) -> None:
        async with self._feed_semaphore:
            try:
                await self._maybe_fire_feed(setting, feed, local_now)
            except Exception:  # noqa: BLE001
                LOGGER.exception(
                    "Feed run failed for guild %s channel %s source %s",
                    setting.guild_id, feed.channel_id, feed.source,
                )
            finally:
                self._feed_run_keys.discard((setting.guild_id, feed.channel_id))

    async def _maybe_fire_feed(self, setting: GuildSettings, feed: SubredditFeed, local_now: datetime) -> None:
        if feed.next_fire is None:
            next_fire = _schedule_next_feed(local_now)
            await self.store.set_feed_next_fire(setting.guild_id, feed.channel_id, next_fire.isoformat())
            return

        next_fire = datetime.fromisoformat(feed.next_fire)
        if local_now < next_fire:
            return

        if next_fire < self._started_at:
            # Overdue from before this process started (restart / downtime):
            # reschedule instead of firing a catch-up post.
            next_fire = _schedule_next_feed(local_now)
            await self.store.set_feed_next_fire(setting.guild_id, feed.channel_id, next_fire.isoformat())
            return

        if _in_proactive_blackout(local_now):
            wake = local_now.replace(hour=7, minute=0, second=0, microsecond=0)
            if wake <= local_now:
                wake += timedelta(days=1)
            next_fire = _schedule_next_feed(wake)
            await self.store.set_feed_next_fire(setting.guild_id, feed.channel_id, next_fire.isoformat())
            return

        # Schedule next fire before the API call so a crash doesn't stall the timer
        next_fire = _schedule_next_feed(local_now)
        await self.store.set_feed_next_fire(setting.guild_id, feed.channel_id, next_fire.isoformat())

        channel = self.get_channel(feed.channel_id)
        if channel is None:
            try:
                channel = await self.fetch_channel(feed.channel_id)
            except discord.NotFound:
                LOGGER.warning(
                    "Feed channel %s not found for guild %s",
                    feed.channel_id,
                    setting.guild_id,
                )
                return

        await _post_subreddit_feed(
            channel=channel,
            source_key=feed.source,
            log_dir=self.config.data_dir / "meme_log",
            guild_id=setting.guild_id,
        )


async def _post_subreddit_feed(
    *,
    channel: discord.abc.Messageable,
    source_key: str,
    log_dir: Path,
    guild_id: int | None,
) -> str:
    """Fetch, evaluate, and post one item for the given source. Returns a human-readable result string."""
    spec = SOURCES.get(source_key)
    if spec is None:
        return f"Unknown source key: {source_key!r}"

    async with httpx.AsyncClient() as client:
        posts = await fetch_subreddit_posts(
            client,
            spec.subreddit,
            sort=spec.sort,
            require_image=spec.require_image,
            max_age_hours=spec.max_age_hours,
        )

    if not posts:
        LOGGER.warning("No posts fetched from r/%s (guild %s)", spec.subreddit, guild_id)
        return f"Could not fetch posts from r/{spec.subreddit} right now. Try again later."

    channel_id: int | None = getattr(channel, "id", None)
    posted_ids: set[str] = meme_log.load_posted_ids(log_dir, channel_id) if channel_id else set()
    candidates = [p for p in posts if p.post_id not in posted_ids]

    if not candidates:
        LOGGER.info("All fetched r/%s posts already posted (guild %s)", spec.subreddit, guild_id)
        return f"All recent r/{spec.subreddit} posts have already been shared here. Check back later."

    chosen = None

    if spec.pipeline == "meme":
        for candidate in candidates:
            is_meme = await ai_processor.evaluate_meme(candidate.title, candidate.flair, candidate.image_url)
            if is_meme:
                chosen = candidate
                break
    else:  # "topic"
        now_ts = time.time()
        for candidate in candidates:
            age_hours = (now_ts - candidate.created_utc) / 3600
            is_topic = await ai_processor.evaluate_f1_topic(
                candidate.title, candidate.flair, candidate.selftext, candidate.score, age_hours
            )
            if is_topic:
                chosen = candidate
                break

    if chosen is None:
        LOGGER.info("No candidate passed evaluation for r/%s (guild %s)", spec.subreddit, guild_id)
        return f"No suitable posts found from r/{spec.subreddit} right now. Try again later."

    if spec.pipeline == "meme":
        caption = await ai_processor.generate_meme_caption(chosen.title)
        display_caption = caption if caption else chosen.title
        embed = discord.Embed(description=f"{display_caption} *({spec.display_label})*")
        embed.set_image(url=chosen.image_url)
    else:
        age_hours = (time.time() - chosen.created_utc) / 3600
        summary = await ai_processor.summarize_f1_post_sk(chosen.title, chosen.selftext, chosen.flair)
        embed = discord.Embed(
            title=chosen.title[:256],
            description=summary,
            url=f"https://reddit.com{chosen.permalink}",
        )
        if chosen.image_url:
            embed.set_image(url=chosen.image_url)
        embed.set_footer(text=spec.display_label)

    await channel.send(embed=embed)

    if channel_id:
        meme_log.mark_posted(log_dir, channel_id, chosen.post_id)

    LOGGER.info(
        "Posted r/%s post %r (score %d) to channel %s (guild %s)",
        spec.subreddit, chosen.post_id, chosen.score, channel_id, guild_id,
    )
    return f"Posted: *{chosen.title[:80]}*"


class DigestAdminCog(commands.Cog):
    def __init__(self, bot: MarketDigestBot) -> None:
        self.bot = bot

    @app_commands.command(name="news_setup", description="Configure daily news posts for this server.")
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_channels=True)
    @app_commands.describe(channel="Channel that should receive the report.")
    @app_commands.describe(first_time_24h="Post time in Budapest time, 24-hour format, for example 15:35.")
    @app_commands.describe(second_time_24h="Optional second post time, for example 21:55. Leave blank for one post per day.")
    @app_commands.describe(language="Digest language.")
    @app_commands.choices(language=[
        app_commands.Choice(name="Sloven\u010dina", value="sk"),
        app_commands.Choice(name="English", value="en"),
    ])
    async def news_setup(
        self,
        interaction: discord.Interaction,
        channel: discord.TextChannel,
        first_time_24h: str,
        second_time_24h: str | None = None,
        language: app_commands.Choice[str] | None = None,
    ) -> None:
        assert interaction.guild_id is not None

        try:
            times_to_parse = [first_time_24h, second_time_24h] if second_time_24h else [first_time_24h]
            post_times = _parse_post_times(*times_to_parse)
        except ValueError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return

        current = await self.bot.store.get(interaction.guild_id)
        setting = GuildSettings(
            guild_id=interaction.guild_id,
            channel_id=channel.id,
            timezone=FIXED_NEWS_TIMEZONE,
            post_times=post_times,
            last_posted_slots=_filter_posted_slots(current.last_posted_slots, post_times),
            language=language.value if language is not None else current.language,
            muted_channel_ids=current.muted_channel_ids,
            paused=False,
        )
        await self.bot.store.upsert(setting)

        await interaction.response.send_message(
            f"Daily news posting enabled for {channel.mention} at {_format_post_times(setting.post_times)} in `{FIXED_NEWS_TIMEZONE}` with language `{_format_language_label(setting.language)}`.",
            ephemeral=True,
        )

    @app_commands.command(name="news_status", description="Show the current news schedule for this server.")
    @app_commands.guild_only()
    async def news_status(self, interaction: discord.Interaction) -> None:
        assert interaction.guild_id is not None
        setting = await self.bot.store.get(interaction.guild_id)

        if setting.channel_id is None:
            await interaction.response.send_message(
                "Daily news posting is currently disabled for this server. Use `/news_setup` to enable it.",
                ephemeral=True,
            )
            return

        channel = interaction.guild.get_channel(setting.channel_id) if interaction.guild else None
        channel_label = channel.mention if isinstance(channel, discord.TextChannel) else f"`{setting.channel_id}`"
        last_posted = _format_last_posted_slots(setting.post_times, setting.last_posted_slots)

        await interaction.response.send_message(
            f"Channel: {channel_label}\nTimes: {_format_post_times(setting.post_times)}\nTimezone: `{FIXED_NEWS_TIMEZONE}`\nLanguage: `{_format_language_label(setting.language)}`\nLast posted: {last_posted}",
            ephemeral=True,
        )

    @app_commands.command(name="news_now", description="Post today's news immediately.")
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_channels=True)
    async def news_now(self, interaction: discord.Interaction) -> None:
        assert interaction.guild_id is not None
        await interaction.response.defer(ephemeral=True, thinking=True)

        setting = await self.bot.store.get(interaction.guild_id)
        target_channel = interaction.channel if isinstance(interaction.channel, discord.TextChannel) else None
        skip_reason = self.bot._claim_digest_post(interaction.guild_id)
        if skip_reason is not None:
            await interaction.followup.send(skip_reason, ephemeral=True)
            return

        if setting.channel_id is None:
            if target_channel is None:
                self.bot._release_digest_post(interaction.guild_id, posted=False)
                await interaction.followup.send(
                    "Run `/news_setup` first, or use this command in a standard text channel.",
                    ephemeral=True,
                )
                return
            setting.channel_id = target_channel.id

        posted = False
        try:
            local_now = datetime.now(UTC).astimezone(self.bot.schedule_timezone)
            due_times = _find_due_post_times(
                local_now=local_now,
                scheduled_times=setting.post_times,
                last_posted_slots=setting.last_posted_slots,
                grace_period=SCHEDULE_GRACE_PERIOD,
            )
            schedule_slot = due_times[0] if len(due_times) == 1 else None
            await self.bot.post_digest_for_setting(
                setting,
                target_timezone=self.bot.schedule_timezone,
                target_channel=target_channel,
                schedule_slot=schedule_slot,
                record_post=schedule_slot is not None,
            )
            posted = True
        except ValueError as exc:
            await interaction.followup.send(f"Digest run failed: `{exc}`", ephemeral=True)
            return
        except discord.Forbidden:
            channel_label = target_channel.mention if target_channel is not None else "this channel"
            await interaction.followup.send(
                f"I can't post in {channel_label}. Give the bot `View Channel`, `Send Messages`, and `Read Message History` there, then try `/news_now` again.",
                ephemeral=True,
            )
            return
        except Exception as exc:  # noqa: BLE001
            LOGGER.exception("Manual digest run failed")
            await interaction.followup.send(f"Digest run failed: `{exc}`", ephemeral=True)
            return
        finally:
            self.bot._release_digest_post(interaction.guild_id, posted=posted)

        await interaction.followup.send("News posted.", ephemeral=True)

    @app_commands.command(name="news_disable", description="Disable the daily news post for this server.")
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_channels=True)
    async def news_disable(self, interaction: discord.Interaction) -> None:
        assert interaction.guild_id is not None
        await self.bot.store.disable(interaction.guild_id)
        await interaction.response.send_message("Daily news posting disabled for this server.", ephemeral=True)

    @app_commands.command(name="news_pause", description="Pause scheduled news posts without losing your settings.")
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_channels=True)
    async def news_pause(self, interaction: discord.Interaction) -> None:
        assert interaction.guild_id is not None
        setting = await self.bot.store.get(interaction.guild_id)
        if setting.channel_id is None:
            await interaction.response.send_message("News posting is not set up. Use `/news_setup` first.", ephemeral=True)
            return
        if setting.paused:
            await interaction.response.send_message("News posting is already paused. Use `/news_resume` to resume.", ephemeral=True)
            return
        await self.bot.store.set_paused(interaction.guild_id, paused=True)
        await interaction.response.send_message("News posting paused. Your schedule is saved — use `/news_resume` to resume.", ephemeral=True)

    @app_commands.command(name="news_resume", description="Resume paused scheduled news posts.")
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_channels=True)
    async def news_resume(self, interaction: discord.Interaction) -> None:
        assert interaction.guild_id is not None
        setting = await self.bot.store.get(interaction.guild_id)
        if setting.channel_id is None:
            await interaction.response.send_message("News posting is not set up. Use `/news_setup` first.", ephemeral=True)
            return
        if not setting.paused:
            await interaction.response.send_message("News posting is not paused.", ephemeral=True)
            return
        await self.bot.store.set_paused(interaction.guild_id, paused=False)
        await interaction.response.send_message(f"News posting resumed. Next post at {_format_post_times(setting.post_times)} `{FIXED_NEWS_TIMEZONE}`.", ephemeral=True)

    @app_commands.command(name="chat_disable", description="Stop the bot from responding to @mentions in this channel.")
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_channels=True)
    async def chat_disable(self, interaction: discord.Interaction) -> None:
        assert interaction.guild_id is not None
        assert interaction.channel_id is not None
        setting = await self.bot.store.get(interaction.guild_id)
        if interaction.channel_id in setting.muted_channel_ids:
            await interaction.response.send_message("Chat is already disabled in this channel.", ephemeral=True)
            return
        await self.bot.store.mute_channel(interaction.guild_id, interaction.channel_id)
        await interaction.response.send_message("Chat disabled in this channel. The bot will no longer respond to @mentions here.", ephemeral=True)

    @app_commands.command(name="chat_enable", description="Allow the bot to respond to @mentions in this channel again.")
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_channels=True)
    async def chat_enable(self, interaction: discord.Interaction) -> None:
        assert interaction.guild_id is not None
        assert interaction.channel_id is not None
        setting = await self.bot.store.get(interaction.guild_id)
        if interaction.channel_id not in setting.muted_channel_ids:
            await interaction.response.send_message("Chat is already enabled in this channel.", ephemeral=True)
            return
        await self.bot.store.unmute_channel(interaction.guild_id, interaction.channel_id)
        await interaction.response.send_message("Chat re-enabled in this channel.", ephemeral=True)

    @app_commands.command(name="chat_proactive_setup", description="Enable proactive AI chat in a channel.")
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_channels=True)
    @app_commands.describe(channel="Channel the bot should monitor and occasionally post in.")
    async def chat_proactive_setup(self, interaction: discord.Interaction, channel: discord.TextChannel) -> None:
        assert interaction.guild_id is not None
        await self.bot.store.set_proactive(interaction.guild_id, enabled=True, channel_id=channel.id)
        await interaction.response.send_message(
            f"Proactive AI chat enabled in {channel.mention}. The bot will jump in randomly every "
            f"{PROACTIVE_WEEKDAY_MIN_MINUTES:.0f}–{PROACTIVE_WEEKDAY_MAX_MINUTES:.0f} min on weekdays "
            f"and every {PROACTIVE_WEEKEND_MIN_MINUTES / 60:.0f}–{PROACTIVE_WEEKEND_MAX_MINUTES / 60:.0f} h "
            f"on weekends, at most {PROACTIVE_MAX_POSTS_PER_DAY}× a day, never between 00:00–07:00.",
            ephemeral=True,
        )

    @app_commands.command(name="chat_proactive_disable", description="Disable proactive AI chat.")
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_channels=True)
    async def chat_proactive_disable(self, interaction: discord.Interaction) -> None:
        assert interaction.guild_id is not None
        await self.bot.store.set_proactive(interaction.guild_id, enabled=False, channel_id=None)
        await interaction.response.send_message("Proactive AI chat disabled.", ephemeral=True)

    @app_commands.command(name="chat_proactive_now", description="Trigger a proactive AI post immediately for testing.")
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_channels=True)
    async def chat_proactive_now(self, interaction: discord.Interaction) -> None:
        assert interaction.guild_id is not None
        await interaction.response.defer(ephemeral=True, thinking=True)

        setting = await self.bot.store.get(interaction.guild_id)
        if not setting.proactive_enabled or setting.proactive_channel_id is None:
            await interaction.followup.send(
                "Proactive chat is not set up. Run `/chat_proactive_setup` first.", ephemeral=True
            )
            return

        if not self.bot.config.openai_mini_api_key:
            await interaction.followup.send("Missing OPENAI_MINI_API_KEY.", ephemeral=True)
            return

        channel = self.bot.get_channel(setting.proactive_channel_id)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(setting.proactive_channel_id)
            except discord.NotFound:
                await interaction.followup.send("Configured channel not found.", ephemeral=True)
                return

        recent: list[dict[str, str]] = []
        async for msg in channel.history(limit=30):
            if msg.author.bot and msg.author != self.bot.user:
                continue
            content = re.sub(r"<@!?\d+>", "", msg.content).strip()
            if content:
                recent.append({
                    "role": "assistant" if msg.author == self.bot.user else "user",
                    "author": msg.author.display_name,
                    "author_id": str(msg.author.id),
                    "content": content,
                })
        recent.reverse()

        if not recent:
            await interaction.followup.send("No recent messages to respond to.", ephemeral=True)
            return

        ctx = _channel_context.load_context(self.bot.config.data_dir, setting.proactive_channel_id)
        channel_context_str = _channel_context.format_context_block(ctx)

        # This manual path used to skip prior statements and never log its own
        # output, so test posts were invisible to every anti-repetition check.
        log_dir = self.bot.config.data_dir / "proactive_log"
        prior_statements = proactive_log.load_recent(log_dir, setting.proactive_channel_id)

        try:
            reply = await get_proactive_response(
                recent,
                digest_text=await self.bot.get_digest_context(setting),
                prior_bot_statements=prior_statements or None,
                channel_context=channel_context_str,
                api_key=self.bot.config.openai_mini_api_key,
            )
        except Exception as exc:  # noqa: BLE001
            LOGGER.exception("chat_proactive_now failed")
            await interaction.followup.send(f"AI call failed: `{exc}`", ephemeral=True)
            return

        if reply is None:
            await interaction.followup.send("AI decided nothing was worth saying (SKIP).", ephemeral=True)
            return

        await channel.send(reply)
        proactive_log.append(log_dir, setting.proactive_channel_id, reply)
        await interaction.followup.send("Posted.", ephemeral=True)

    @news_setup.error
    @news_status.error
    @news_now.error
    @news_disable.error
    @news_pause.error
    @news_resume.error
    @chat_disable.error
    @chat_enable.error
    @chat_proactive_setup.error
    @chat_proactive_disable.error
    @chat_proactive_now.error
    async def admin_command_error(self, interaction: discord.Interaction, error: app_commands.AppCommandError) -> None:
        await _handle_app_command_error(interaction, error)


async def _handle_app_command_error(
    interaction: discord.Interaction,
    error: app_commands.AppCommandError,
) -> None:
    if isinstance(error, app_commands.errors.MissingPermissions):
        message = "You need `Manage Channels` permission to use that command."
    elif isinstance(error, app_commands.errors.NoPrivateMessage):
        message = "This command can only be used in a server."
    else:
        message = f"Command failed: `{error}`"

    if interaction.response.is_done():
        await interaction.followup.send(message, ephemeral=True)
    else:
        await interaction.response.send_message(message, ephemeral=True)


def _parse_time_24h(value: str) -> tuple[int, int]:
    text = value.strip()
    parts = text.split(":")
    if len(parts) != 2:
        raise ValueError("Time must use `HH:MM` 24-hour format, for example `08:30`.")

    try:
        hour = int(parts[0])
        minute = int(parts[1])
    except ValueError as exc:
        raise ValueError("Time must use `HH:MM` 24-hour format, for example `08:30`.") from exc

    if not 0 <= hour <= 23 or not 0 <= minute <= 59:
        raise ValueError("Time must use a valid 24-hour clock, for example `08:30` or `17:45`.")
    return hour, minute


def _parse_post_times(*values: str) -> list[str]:
    normalized = sorted({_normalize_time_value(value) for value in values}, key=_time_sort_key)
    if len(normalized) != len(values):
        raise ValueError("The two scheduled times must be different.")
    return normalized  # 1 or 2 entries


def _normalize_time_value(value: str) -> str:
    hour, minute = _parse_time_24h(value)
    return f"{hour:02d}:{minute:02d}"


def _time_sort_key(value: str) -> tuple[int, int]:
    hour_text, minute_text = value.split(":")
    return int(hour_text), int(minute_text)


def _find_due_post_times(
    *,
    local_now: datetime,
    scheduled_times: list[str],
    last_posted_slots: dict[str, str],
    grace_period: timedelta = SCHEDULE_GRACE_PERIOD,
) -> list[str]:
    due_times: list[str] = []
    target_date = local_now.date().isoformat()

    for scheduled_time in sorted({_normalize_time_value(value) for value in scheduled_times}, key=_time_sort_key):
        scheduled_hour, scheduled_minute = _parse_time_24h(scheduled_time)
        scheduled_dt = local_now.replace(
            hour=scheduled_hour,
            minute=scheduled_minute,
            second=0,
            microsecond=0,
        )
        if local_now < scheduled_dt:
            continue
        if local_now - scheduled_dt > grace_period:
            continue
        if last_posted_slots.get(scheduled_time) == target_date:
            continue
        due_times.append(scheduled_time)

    return due_times


def _filter_weekend_slots(
    weekday: int,
    scheduled_times: list[str],
    due_times: list[str],
) -> list[str]:
    if weekday == 5:
        return []
    if weekday == 6:
        if not scheduled_times:
            return []
        normalized = sorted(
            {_normalize_time_value(value) for value in scheduled_times},
            key=_time_sort_key,
        )
        if not normalized:
            return []
        evening_slot = normalized[-1]
        return [t for t in due_times if t == evening_slot]
    return due_times


def _digest_post_block_reason(
    *,
    guild_id: int,
    active_posts: set[int],
    recent_posts: dict[int, datetime],
    now: datetime,
    recent_window: timedelta = RECENT_DIGEST_WINDOW,
) -> str | None:
    if guild_id in active_posts:
        return "A news digest is already being generated for this server."

    previous_posted_at = recent_posts.get(guild_id)
    if previous_posted_at is not None and now - previous_posted_at <= recent_window:
        return "A news digest was just posted here. Wait a moment, then try `/news_now` again if you want a refresh."

    return None


def _filter_posted_slots(last_posted_slots: dict[str, str], post_times: list[str]) -> dict[str, str]:
    return {
        scheduled_time: last_posted_slots[scheduled_time]
        for scheduled_time in post_times
        if scheduled_time in last_posted_slots
    }


def _format_post_times(post_times: list[str]) -> str:
    return ", ".join(f"`{scheduled_time}`" for scheduled_time in post_times)


def _format_last_posted_slots(post_times: list[str], last_posted_slots: dict[str, str]) -> str:
    parts = []
    for scheduled_time in post_times:
        parts.append(f"`{scheduled_time}` -> `{last_posted_slots.get(scheduled_time, 'never')}`")
    return ", ".join(parts)


def _format_language_label(language: str) -> str:
    if language == "sk":
        return "Slovak"
    return "English"


def _skip_reply_emoji(guild: discord.Guild | None, client_emojis: list[discord.Emoji]) -> str:
    for emoji in getattr(guild, "emojis", []):
        if emoji.name.lower() == SKIP_REPLY_EMOJI_NAME:
            return str(emoji)

    for emoji in client_emojis:
        if emoji.name.lower() == SKIP_REPLY_EMOJI_NAME:
            return str(emoji)

    return SKIP_REPLY_EMOJI_FALLBACK


def _in_proactive_blackout(local_now: datetime) -> bool:
    """True between 00:00 and 07:00 local time."""
    return local_now.hour < 7


def _schedule_next_proactive(now: datetime, *, is_weekend: bool) -> datetime:
    """Return a random future datetime for the next proactive post.

    The old weekday window was 0-45 minutes, so the bot attempted 20-40 posts a
    day. Combined with a prompt forbidding it from revisiting any earlier topic,
    that left it manufacturing novel takes to have something to say. Firing less
    often is what makes "nothing worth adding" a realistic outcome.
    """
    if is_weekend:
        mins = random.uniform(PROACTIVE_WEEKEND_MIN_MINUTES, PROACTIVE_WEEKEND_MAX_MINUTES)
    else:
        mins = random.uniform(PROACTIVE_WEEKDAY_MIN_MINUTES, PROACTIVE_WEEKDAY_MAX_MINUTES)
    candidate = now + timedelta(minutes=mins)
    if _in_proactive_blackout(candidate):
        candidate = candidate.replace(hour=7, minute=0, second=0, microsecond=0)
        candidate += timedelta(minutes=random.uniform(0.0, 30.0))
    return candidate


def _schedule_next_feed(now: datetime) -> datetime:
    """Return a random future datetime for the next feed post (3-4x per day cadence).

    Fires randomly 3-6 hours from now, skipping the 00:00-07:00 blackout window.
    """
    hours = random.uniform(3.0, 6.0)
    candidate = now + timedelta(hours=hours)
    if _in_proactive_blackout(candidate):
        candidate = candidate.replace(hour=7, minute=0, second=0, microsecond=0)
        candidate += timedelta(minutes=random.uniform(0.0, 60.0))
    return candidate



class MemeCog(commands.Cog):
    def __init__(self, bot: MarketDigestBot) -> None:
        self.bot = bot

    @app_commands.command(name="meme_setup", description="Enable automatic WSB meme posts for this server.")
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_channels=True)
    @app_commands.describe(channel="Channel that should receive meme posts.")
    async def meme_setup(
        self,
        interaction: discord.Interaction,
        channel: discord.TextChannel,
    ) -> None:
        assert interaction.guild_id is not None
        await self.bot.store.set_meme(interaction.guild_id, enabled=True, channel_id=channel.id)
        await interaction.response.send_message(
            f"WSB meme auto-posting enabled for {channel.mention}. "
            "Memes will be shared 3-4 times per day between 07:00 and midnight (Budapest time).",
            ephemeral=True,
        )

    @app_commands.command(name="meme_disable", description="Stop automatic WSB meme posts for this server.")
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_channels=True)
    async def meme_disable(self, interaction: discord.Interaction) -> None:
        assert interaction.guild_id is not None
        await self.bot.store.set_meme(interaction.guild_id, enabled=False, channel_id=None)
        await interaction.response.send_message("WSB meme auto-posting disabled.", ephemeral=True)

    @app_commands.command(name="meme_now", description="Post a WSB meme right now (for testing).")
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_channels=True)
    async def meme_now(self, interaction: discord.Interaction) -> None:
        assert interaction.guild_id is not None
        await interaction.response.defer(ephemeral=True)

        feeds = await self.bot.store.list_feeds(interaction.guild_id)
        wsb_feed = next((f for f in feeds if f.source == "wsb" and f.enabled), None)
        if wsb_feed is None:
            await interaction.followup.send(
                "WSB meme posting is not configured. Use `/meme_setup #channel` first.",
                ephemeral=True,
            )
            return

        channel = self.bot.get_channel(wsb_feed.channel_id)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(wsb_feed.channel_id)
            except discord.NotFound:
                await interaction.followup.send("Meme channel not found.", ephemeral=True)
                return

        result = await _post_subreddit_feed(
            channel=channel,
            source_key="wsb",
            log_dir=self.bot.config.data_dir / "meme_log",
            guild_id=interaction.guild_id,
        )
        await interaction.followup.send(result, ephemeral=True)

    @app_commands.command(name="meme_status", description="Show the current meme posting configuration.")
    @app_commands.guild_only()
    async def meme_status(self, interaction: discord.Interaction) -> None:
        assert interaction.guild_id is not None
        feeds = await self.bot.store.list_feeds(interaction.guild_id)
        wsb_feed = next((f for f in feeds if f.source == "wsb" and f.enabled), None)

        if wsb_feed is None:
            await interaction.response.send_message("Meme auto-posting is **disabled**.", ephemeral=True)
            return

        next_fire_text = "scheduling on next tick"
        if wsb_feed.next_fire:
            try:
                nf = datetime.fromisoformat(wsb_feed.next_fire).astimezone(ZoneInfo(FIXED_NEWS_TIMEZONE))
                next_fire_text = nf.strftime("%Y-%m-%d %H:%M %Z")
            except ValueError:
                pass

        channel_mention = f"<#{wsb_feed.channel_id}>"
        await interaction.response.send_message(
            f"Meme auto-posting is **enabled** in {channel_mention}.\n"
            f"Next fire: `{next_fire_text}`\n"
            f"Tip: pouzi `/subreddit_setup` nabuduce.",
            ephemeral=True,
        )

    @meme_setup.error
    @meme_disable.error
    @meme_now.error
    @meme_status.error
    async def meme_command_error(self, interaction: discord.Interaction, error: app_commands.AppCommandError) -> None:
        await _handle_app_command_error(interaction, error)


class SubredditCog(commands.Cog):
    def __init__(self, bot: MarketDigestBot) -> None:
        self.bot = bot

    @app_commands.command(name="subreddit_setup", description="Bind a channel to a subreddit feed (wsb or f1).")
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_channels=True)
    @app_commands.describe(channel="Kanal pre prispevky.", source="Zdroj obsahu.")
    @app_commands.choices(source=[
        app_commands.Choice(name="wallstreetbets (memy)", value="wsb"),
        app_commands.Choice(name="formula1 (novinky)", value="f1"),
    ])
    async def subreddit_setup(
        self,
        interaction: discord.Interaction,
        channel: discord.TextChannel,
        source: app_commands.Choice[str],
    ) -> None:
        assert interaction.guild_id is not None
        spec = SOURCES.get(source.value)
        label = spec.display_label if spec else source.value
        await self.bot.store.upsert_feed(interaction.guild_id, channel.id, source.value)
        await interaction.response.send_message(
            f"Kanal {channel.mention} prepojeny so zdrojom **{label}**. "
            "Prvy prispevok do 3 az 6 hodin.",
            ephemeral=True,
        )

    @app_commands.command(name="subreddit_disable", description="Stop posting from the chosen channel.")
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_channels=True)
    @app_commands.describe(channel="Kanal, ktory chces odpojit.")
    async def subreddit_disable(
        self,
        interaction: discord.Interaction,
        channel: discord.TextChannel,
    ) -> None:
        assert interaction.guild_id is not None
        await self.bot.store.remove_feed(interaction.guild_id, channel.id)
        await interaction.response.send_message(
            f"Feed pre kanal {channel.mention} vypnuty.",
            ephemeral=True,
        )

    @app_commands.command(name="subreddit_now", description="Post one item to the channel right now.")
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_channels=True)
    @app_commands.describe(channel="Kanal, do ktoreho chces prispevok.")
    async def subreddit_now(
        self,
        interaction: discord.Interaction,
        channel: discord.TextChannel,
    ) -> None:
        assert interaction.guild_id is not None
        await interaction.response.defer(ephemeral=True)

        feeds = await self.bot.store.list_feeds(interaction.guild_id)
        feed = next((f for f in feeds if f.channel_id == channel.id and f.enabled), None)
        if feed is None:
            await interaction.followup.send(
                f"Kanal {channel.mention} nema ziadny aktivny feed. "
                "Pouzi `/subreddit_setup` najprv.",
                ephemeral=True,
            )
            return

        result = await _post_subreddit_feed(
            channel=channel,
            source_key=feed.source,
            log_dir=self.bot.config.data_dir / "meme_log",
            guild_id=interaction.guild_id,
        )
        await interaction.followup.send(result, ephemeral=True)

    @app_commands.command(name="subreddit_status", description="List subreddit feed bindings for this server.")
    @app_commands.guild_only()
    async def subreddit_status(self, interaction: discord.Interaction) -> None:
        assert interaction.guild_id is not None
        feeds = await self.bot.store.list_feeds(interaction.guild_id)
        active = [f for f in feeds if f.enabled]

        if not active:
            await interaction.response.send_message("Ziadne aktivne subreddit feedy.", ephemeral=True)
            return

        lines: list[str] = []
        for feed in active:
            spec = SOURCES.get(feed.source)
            label = spec.display_label if spec else feed.source
            next_fire_text = "scheduling on next tick"
            if feed.next_fire:
                try:
                    nf = datetime.fromisoformat(feed.next_fire).astimezone(ZoneInfo(FIXED_NEWS_TIMEZONE))
                    next_fire_text = nf.strftime("%Y-%m-%d %H:%M %Z")
                except ValueError:
                    pass
            lines.append(f"<#{feed.channel_id}> — **{label}** — dalsi prispevok: `{next_fire_text}`")

        await interaction.response.send_message("\n".join(lines), ephemeral=True)

    @subreddit_setup.error
    @subreddit_disable.error
    @subreddit_now.error
    @subreddit_status.error
    async def subreddit_command_error(
        self, interaction: discord.Interaction, error: app_commands.AppCommandError
    ) -> None:
        await _handle_app_command_error(interaction, error)


class F1Cog(commands.Cog):
    def __init__(self, bot: MarketDigestBot) -> None:
        self.bot = bot

    @app_commands.command(name="f1_setup", description="Set the channel for F1 race-weekend digests.")
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_channels=True)
    @app_commands.describe(channel="Kanál pre F1 výstupy.")
    async def f1_setup(
        self,
        interaction: discord.Interaction,
        channel: discord.TextChannel,
    ) -> None:
        assert interaction.guild_id is not None
        await self.bot.store.set_f1_channel(interaction.guild_id, channel.id)
        await interaction.response.send_message(
            f"🏁 F1 výstupy pôjdu do {channel.mention}. Týždenný prehľad 24h pred FP1, "
            "top 10 po každom tréningu/kvalifikácii/šprinte/pretekoch, aktualizované "
            "poradie po pretekoch.",
            ephemeral=True,
        )

    @app_commands.command(name="f1_disable", description="Stop posting F1 digests in this server.")
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_channels=True)
    async def f1_disable(self, interaction: discord.Interaction) -> None:
        assert interaction.guild_id is not None
        await self.bot.store.disable_f1(interaction.guild_id)
        await interaction.response.send_message("F1 výstupy vypnuté.", ephemeral=True)

    @app_commands.command(name="f1_status", description="Show the F1 digest configuration for this server.")
    @app_commands.guild_only()
    async def f1_status(self, interaction: discord.Interaction) -> None:
        assert interaction.guild_id is not None
        setting = await self.bot.store.get(interaction.guild_id)
        if not setting.f1_enabled or setting.f1_channel_id is None:
            await interaction.response.send_message(
                "F1 výstupy nie sú nastavené. Použi `/f1_setup #kanal`.",
                ephemeral=True,
            )
            return

        # The schedule fetch can outlast Discord's 3-second response window.
        await interaction.response.defer(ephemeral=True, thinking=True)
        now = datetime.now(UTC)
        season = now.year
        try:
            weekends = await self.bot.f1_schedule_client.get_season(season)
        except Exception as exc:  # noqa: BLE001
            await interaction.followup.send(f"Chyba pri načítaní rozpisu: {exc}", ephemeral=True)
            return

        from .f1_schedule import find_active_weekend, find_next_weekend
        from .f1_runner import list_events

        active = find_active_weekend(weekends, now) or find_next_weekend(weekends, now)
        lines = [
            f"🏁 F1 kanál: <#{setting.f1_channel_id}>",
            f"Posledných poslaných udalostí: {len(setting.f1_posted_sessions)}",
        ]
        if active:
            lines.append(f"Ďalšie preteky: **{active.race_name}** (kolo {active.round})")
            events = list_events(active)
            upcoming = [ev for ev in events if ev.fire_time >= now - timedelta(minutes=5)][:5]
            if upcoming:
                tz = ZoneInfo(FIXED_NEWS_TIMEZONE)
                lines.append("Najbližšie udalosti:")
                for ev in upcoming:
                    local = ev.fire_time.astimezone(tz)
                    lines.append(f"• `{ev.key}` — {local.strftime('%a %d.%m. %H:%M')}")
        else:
            lines.append("Momentálne nie je aktívny pretekárský víkend.")

        await interaction.followup.send("\n".join(lines), ephemeral=True)

    @app_commands.command(name="f1_now", description="Manually post an F1 event to the configured channel.")
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_channels=True)
    @app_commands.describe(event="Ktorú udalosť poslať.")
    @app_commands.choices(event=[
        app_commands.Choice(name="Týždenný prehľad", value="preview"),
        app_commands.Choice(name="Top 10 — FP1", value="fp1"),
        app_commands.Choice(name="Top 10 — FP2", value="fp2"),
        app_commands.Choice(name="Top 10 — FP3", value="fp3"),
        app_commands.Choice(name="Top 10 — Šprintová kvalifikácia", value="sq"),
        app_commands.Choice(name="Top 10 — Šprint", value="sprint"),
        app_commands.Choice(name="Top 10 — Kvalifikácia", value="quali"),
        app_commands.Choice(name="Top 10 — Preteky", value="race"),
        app_commands.Choice(name="Aktualizované poradie", value="standings"),
        app_commands.Choice(name="Správy pred kvalifikáciou", value="pre_quali"),
    ])
    async def f1_now(
        self,
        interaction: discord.Interaction,
        event: app_commands.Choice[str],
    ) -> None:
        assert interaction.guild_id is not None
        await interaction.response.defer(ephemeral=True)
        setting = await self.bot.store.get(interaction.guild_id)
        if not setting.f1_enabled or setting.f1_channel_id is None:
            await interaction.followup.send(
                "F1 výstupy nie sú nastavené. Použi `/f1_setup #kanal`.",
                ephemeral=True,
            )
            return
        try:
            content, weekend = await f1_runner.build_manual_event(
                event.value,
                schedule_client=self.bot.f1_schedule_client,
                now=datetime.now(UTC),
            )
        except Exception as exc:  # noqa: BLE001
            LOGGER.exception("f1_now failed")
            await interaction.followup.send(f"Chyba: {exc}", ephemeral=True)
            return
        if content is None:
            await interaction.followup.send(
                "Dáta ešte nie sú dostupné alebo pretekársky víkend nebol nájdený.",
                ephemeral=True,
            )
            return
        await self.bot._post_f1_message(setting.f1_channel_id, content)
        weekend_label = weekend.race_name if weekend else "aktuálny víkend"
        await interaction.followup.send(f"Poslané do <#{setting.f1_channel_id}> ({weekend_label}).", ephemeral=True)

    @f1_setup.error
    @f1_disable.error
    @f1_status.error
    @f1_now.error
    async def f1_command_error(
        self, interaction: discord.Interaction, error: app_commands.AppCommandError
    ) -> None:
        await _handle_app_command_error(interaction, error)


def run() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    config = AppConfig.from_env()
    bot = MarketDigestBot(config)
    bot.run(config.discord_token, log_handler=None)
