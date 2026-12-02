"""Repository helper bot: answers project questions in the owner's Discord server.

Runs from the same image as the news bot when BOT_PROFILE=helper.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections import defaultdict, deque
from collections.abc import Callable
import datetime as _dt
from datetime import UTC, date, datetime, timedelta
from enum import Enum
from pathlib import Path
from typing import Any

import discord
from discord import app_commands
from discord.ext import commands, tasks

from .. import claude_client
from ..context_summarizer import _call_nano
from ..storage import atomic_write_json
from . import channel_summaries
from .answer import ATTACHMENT_QUESTION, EMPTY_QUESTION, ESCALATE_TOKEN, Question, answer_question
from .attachments import Attachments, load_attachments, pick_sources, with_attachment_names
from .config import HelperConfig
from .discord_text import split_for_discord
from .knowledge import KnowledgeBase, load_repo_specs
from .live_status import LiveStatusCog
from .social.cog import SocialPanelCog
from .memory import MemoryStore, format_entries, is_capturable
from .timezone import TimezoneCog

LOGGER = logging.getLogger("market_digest_bot.helper")

RECENT_MESSAGES = 20
_READ_CHANNEL_MESSAGES = 50
_RECENT_MESSAGE_CHARS = 500
_REPLIED_TO_CHARS = 1500
_DM_MEMBER_CACHE_SECONDS = 3600.0


class Trigger(Enum):
    ANSWER_NOW = "answer_now"
    CAPTURE_MEMORY = "capture_memory"
    IGNORE = "ignore"


def classify_trigger(
    *,
    author_id: int,
    author_is_bot: bool,
    owner_id: int,
    bot_id: int,
    is_dm: bool,
    mentions_bot: bool,
    reply_to_author_id: int | None,
) -> Trigger:
    """Decide what a new message asks of the bot.

    The mention flag comes from the message text, not from the reply ping
    Discord adds by default, so a plain reply to someone isn't a mention.
    """
    if author_is_bot:
        return Trigger.IGNORE
    if author_id == owner_id:
        if is_dm or mentions_bot:
            return Trigger.ANSWER_NOW
        if reply_to_author_id is not None and reply_to_author_id != owner_id:
            return Trigger.CAPTURE_MEMORY
        return Trigger.IGNORE
    if is_dm or mentions_bot or reply_to_author_id == bot_id:
        return Trigger.ANSWER_NOW
    return Trigger.IGNORE


def readable_content(content: str, *, bot_id: int, bot_role_id: int | None, names: dict[int, str]) -> str:
    """Message text with the bot's own mention removed and other mentions as @names."""
    text = re.sub(rf"<@!?{bot_id}>", "", content)
    if bot_role_id is not None:
        text = text.replace(f"<@&{bot_role_id}>", "")
    text = re.sub(r"<@!?(\d+)>", lambda m: "@" + names.get(int(m.group(1)), "someone"), text)
    text = re.sub(r"<@&\d+>", "@role", text)
    return text.strip()


def _channel_key(name: str) -> str:
    """'🏒・nhl-legacy', '#NHL Legacy' and 'nhl_legacy' all become 'nhl-legacy'."""
    text = re.sub(r"[\s_]+", "-", name.lower())
    text = re.sub(r"[^a-z0-9-]", "", text)
    return re.sub(r"-+", "-", text).strip("-")


def find_channel(channels: list[Any], name: str) -> Any | None:
    """Match a channel by name, ignoring emoji prefixes, case and separators."""
    raw = name.strip().lstrip("#").lower()
    for channel in channels:
        if channel.name.lower() == raw:
            return channel
    key = _channel_key(name)
    if not key:
        return None
    for channel in channels:
        if _channel_key(channel.name) == key:
            return channel
    partial = [channel for channel in channels if key in _channel_key(channel.name)]
    return partial[0] if len(partial) == 1 else None


def _no_channel(name: str, channels: list[Any]) -> str:
    return f"No channel matching '{name}'. Channels: {', '.join(channel.name for channel in channels)}"


def render_answer(text: str, *, owner_id: int, asker_is_owner: bool) -> tuple[str, bool]:
    """Swap the escalation marker for an owner ping. Returns (text, pings_owner)."""
    if ESCALATE_TOKEN not in text:
        return text, False
    replacement = "" if asker_is_owner else f"<@{owner_id}>"
    rendered = re.sub(r"\n{3,}", "\n\n", text.replace(ESCALATE_TOKEN, replacement)).strip()
    return rendered, not asker_is_owner


class RateLimiter:
    """One answer per user per cooldown, and a rolling hourly cap per guild."""

    def __init__(
        self,
        *,
        user_cooldown_seconds: float = 20.0,
        guild_limit: int = 40,
        guild_window_seconds: float = 3600.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.user_cooldown_seconds = user_cooldown_seconds
        self.guild_limit = guild_limit
        self.guild_window_seconds = guild_window_seconds
        self._clock = clock
        self._last_by_user: dict[int, float] = {}
        self._hits_by_guild: defaultdict[int, deque[float]] = defaultdict(deque)

    def allow(self, user_id: int, guild_id: int) -> bool:
        now = self._clock()
        last = self._last_by_user.get(user_id)
        if last is not None and now - last < self.user_cooldown_seconds:
            return False
        hits = self._hits_by_guild[guild_id]
        while hits and now - hits[0] >= self.guild_window_seconds:
            hits.popleft()
        if len(hits) >= self.guild_limit:
            return False
        self._last_by_user[user_id] = now
        hits.append(now)
        return True


class DailySpend:
    """Estimated Claude spend per UTC day, saved so a restart doesn't reset it.

    The cap is checked before a question starts, so the last answer of a day
    can run a little past it.
    """

    def __init__(
        self, path: Path, budget_usd: float, *, today: Callable[[], str] = lambda: datetime.now(UTC).date().isoformat()
    ) -> None:
        self.path = path
        self.budget_usd = budget_usd
        self._today = today
        self._day = today()
        self._spent = 0.0
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if raw.get("day") == self._day:
                self._spent = float(raw.get("spent_usd", 0.0))
        except (OSError, ValueError, TypeError, AttributeError):
            pass

    def _roll(self) -> None:
        today = self._today()
        if today != self._day:
            self._day = today
            self._spent = 0.0

    def spent(self) -> float:
        self._roll()
        return self._spent

    def exhausted(self) -> bool:
        return self.budget_usd > 0 and self.spent() >= self.budget_usd

    def add(self, cost_usd: float) -> None:
        self._roll()
        self._spent += cost_usd
        try:
            atomic_write_json(self.path, {"day": self._day, "spent_usd": round(self._spent, 6)})
        except OSError:
            LOGGER.warning("Could not save the helper spend file %s", self.path)


class HelperBot(commands.Bot):
    def __init__(self, config: HelperConfig) -> None:
        intents = discord.Intents.default()
        intents.message_content = True
        super().__init__(
            # Prefix commands are unused: on_message never calls process_commands.
            command_prefix=commands.when_mentioned,
            intents=intents,
            help_command=None,
            # Nothing pings by default; an escalation allows the owner explicitly.
            allowed_mentions=discord.AllowedMentions.none(),
        )
        self.config = config
        self.kb = KnowledgeBase(config.data_dir, load_repo_specs(), github_token=config.github_token)
        self.memory = MemoryStore(config.data_dir / "helper" / "memory.json")
        self.rate_limiter = RateLimiter()
        self.spend = DailySpend(config.data_dir / "helper" / "spend.json", config.daily_budget_usd)
        self.summaries = channel_summaries.SummaryStore(config.data_dir / "helper" / "channel_summaries")
        self._summary_lock = asyncio.Lock()
        self.owner_name = "the owner"
        self._guild_objects = [discord.Object(id=guild_id) for guild_id in sorted(config.guild_ids)]
        self._dm_members: dict[int, tuple[float, bool]] = {}

    # --- Lifecycle -------------------------------------------------------

    async def setup_hook(self) -> None:
        claude_client.configure(api_key=self.config.anthropic_api_key)
        self.kb.load()
        try:
            owner = await self.fetch_user(self.config.owner_id)
            self.owner_name = owner.global_name or owner.name
        except discord.HTTPException:
            LOGGER.warning("Could not look up HELPER_OWNER_ID %s; using a generic name", self.config.owner_id)

        await self.add_cog(HelperCog(self), guilds=self._guild_objects)
        await self.add_cog(TimezoneCog(), guilds=self._guild_objects)
        if self.config.status_channel_id is not None:
            await self.add_cog(LiveStatusCog(self), guilds=self._guild_objects)
        if self.config.social is not None:
            await self.add_cog(SocialPanelCog(self), guilds=self._guild_objects)
        self.tree.add_command(
            app_commands.ContextMenu(name="Remember as answer", callback=_remember_as_answer),
            guilds=self._guild_objects,
        )
        for guild in self._guild_objects:
            try:
                synced = await self.tree.sync(guild=guild)
                LOGGER.info("Synced %s helper commands to guild %s", len(synced), guild.id)
            except discord.HTTPException as exc:
                LOGGER.warning("Command sync failed for guild %s (is the bot in it?): %s", guild.id, exc)

        self._repo_sync_task.change_interval(hours=self.config.refresh_hours)
        self._repo_sync_task.start()
        self._summary_task.start()
        LOGGER.info(
            "Helper ready: %s, effort %s, daily budget %s, %s remembered answers, summaries %s, Overtime panel %s, "
            "social panel %s",
            self.config.model,
            self.config.effort,
            f"${self.config.daily_budget_usd:.2f}" if self.config.daily_budget_usd else "off",
            len(self.memory),
            "on" if self.config.openai_api_key else "off (no OPENAI_NANO_API_KEY)",
            f"on (channel {self.config.status_channel_id})" if self.config.status_channel_id else "off",
            f"on (channel {self.config.social.channel_id})" if self.config.social else "off",
        )

    async def close(self) -> None:
        for loop in (self._repo_sync_task, self._summary_task):
            if loop.is_running():
                loop.cancel()
        await super().close()

    async def on_ready(self) -> None:
        LOGGER.info("Logged in as %s (%s)", self.user, getattr(self.user, "id", "unknown"))
        for guild in self.guilds:
            if guild.id not in self.config.guild_ids:
                # Not left automatically: a typo in HELPER_GUILD_IDS would make
                # the bot leave the real server. Public Bot is off, so only the
                # owner can add it anywhere.
                LOGGER.warning("Ignoring guild %s (%s): not in HELPER_GUILD_IDS", guild.name, guild.id)

    @tasks.loop(hours=6)
    async def _repo_sync_task(self) -> None:
        try:
            await self.kb.sync_all()
        except Exception:  # noqa: BLE001 - an escaping exception stops the loop for good
            LOGGER.exception("Repo sync failed")

    # --- Channel summaries -----------------------------------------------

    @tasks.loop(time=_dt.time(hour=4, tzinfo=UTC))
    async def _summary_task(self) -> None:
        await self._refresh_summaries()

    @_summary_task.before_loop
    async def _before_summary_task(self) -> None:
        await self.wait_until_ready()
        # Catch up on days missed while the bot was down, and backfill new channels.
        await self._refresh_summaries()

    def _summary_channels(self) -> list[discord.TextChannel]:
        channels: list[discord.TextChannel] = []
        for guild in self.guilds:
            if guild.id not in self.config.guild_ids:
                continue
            for channel in guild.text_channels:
                permissions = channel.permissions_for(guild.me)
                if permissions.view_channel and permissions.read_message_history:
                    channels.append(channel)
                else:
                    LOGGER.warning(
                        "Skipping #%s for summaries: missing %s",
                        channel.name,
                        "view_channel" if not permissions.view_channel else "read_message_history",
                    )
        return channels

    async def _refresh_summaries(self) -> None:
        api_key = self.config.openai_api_key
        if not api_key:
            return

        async def summarize(system: str, user: str) -> str:
            return await _call_nano(system, user, api_key)

        async with self._summary_lock:
            yesterday = datetime.now(UTC).date() - timedelta(days=1)
            for channel in self._summary_channels():
                try:
                    await self._summarize_channel(channel, yesterday, summarize)
                except Exception:  # noqa: BLE001 - one channel must not stop the others or the loop
                    LOGGER.exception("Summary refresh failed for #%s", channel.name)

    async def _summarize_channel(
        self, channel: discord.TextChannel, yesterday: date, summarize: channel_summaries.Summarize
    ) -> None:
        summary = self.summaries.get(channel.id)
        start = channel_summaries.first_day_to_process(summary, yesterday)
        if start > yesterday:
            return
        last_id = channel.last_message_id
        if last_id is None or discord.utils.snowflake_time(last_id).date() < start:
            by_day: dict[date, list[dict]] = {}
        else:
            by_day = await self._messages_by_day(channel, start, yesterday)

        day = start
        while day <= yesterday:
            try:
                summary = await channel_summaries.advance_day(
                    summary, channel_name=channel.name, day=day, messages=by_day.get(day, []), summarize=summarize
                )
            except Exception:  # noqa: BLE001 - keep the days done so far; retry this one next run
                LOGGER.exception("Summary of #%s for %s failed; retrying next run", channel.name, day)
                break
            day += timedelta(days=1)
        self.summaries.save(channel.id, summary)
        if by_day:
            LOGGER.info("Summarized #%s through %s (%s active days)", channel.name, summary.processed_through, len(by_day))

    async def _messages_by_day(self, channel: discord.TextChannel, start: date, end: date) -> dict[date, list[dict]]:
        by_day: dict[date, list[dict]] = defaultdict(list)
        after = datetime.combine(start, _dt.time.min, UTC)
        before = datetime.combine(end + timedelta(days=1), _dt.time.min, UTC)
        async for message in channel.history(limit=None, after=after, before=before, oldest_first=True):
            # Other bots are noise; the helper's own answers show what was already answered.
            if message.author.bot and (self.user is None or message.author.id != self.user.id):
                continue
            content = self._line_text(message)
            if content:
                by_day[message.created_at.date()].append(
                    {
                        "author": message.author.display_name,
                        "author_id": message.author.id,
                        "timestamp": message.created_at.isoformat(),
                        "content": content,
                    }
                )
        return by_day

    # --- Messages --------------------------------------------------------

    async def on_message(self, message: discord.Message) -> None:
        if self.user is None or message.author.bot:
            return
        is_dm = message.guild is None
        if not is_dm and message.guild.id not in self.config.guild_ids:
            return

        owner_id = self.config.owner_id
        reference = await self._resolve_reference(message)
        bot_role = message.guild.self_role if message.guild else None
        trigger = classify_trigger(
            author_id=message.author.id,
            author_is_bot=message.author.bot,
            owner_id=owner_id,
            bot_id=self.user.id,
            is_dm=is_dm,
            mentions_bot=self.user.id in message.raw_mentions
            or (bot_role is not None and bot_role.id in message.raw_role_mentions),
            reply_to_author_id=reference.author.id if reference is not None else None,
        )

        if trigger is Trigger.CAPTURE_MEMORY:
            await self._capture(message, reference)
        elif trigger is Trigger.ANSWER_NOW:
            if is_dm and not await self._may_use_dm(message.author.id):
                return
            await self._answer(message, reference)

    async def _resolve_reference(self, message: discord.Message) -> discord.Message | None:
        ref = message.reference
        if ref is None or ref.message_id is None:
            return None
        if isinstance(ref.resolved, discord.Message):
            return ref.resolved
        if isinstance(ref.resolved, discord.DeletedReferencedMessage):
            return None
        try:
            return await message.channel.fetch_message(ref.message_id)
        except discord.HTTPException:
            return None

    def _readable(self, message: discord.Message) -> str:
        bot_role = message.guild.self_role if message.guild else None
        return readable_content(
            message.content,
            bot_id=self.user.id if self.user else 0,
            bot_role_id=bot_role.id if bot_role else None,
            names={user.id: user.display_name for user in message.mentions},
        )

    def _line_text(self, message: discord.Message, limit: int | None = None) -> str:
        """Readable text, cut to `limit`, plus the names of any attached files."""
        return with_attachment_names(self._readable(message)[:limit], message.attachments)

    async def _may_use_dm(self, user_id: int) -> bool:
        """DMs are open to the owner and to members of the allowed guilds."""
        if user_id == self.config.owner_id:
            return True
        cached = self._dm_members.get(user_id)
        if cached is not None and time.monotonic() - cached[0] < _DM_MEMBER_CACHE_SECONDS:
            return cached[1]
        allowed = False
        for guild_id in self.config.guild_ids:
            guild = self.get_guild(guild_id)
            if guild is None:
                continue
            if guild.get_member(user_id) is not None:
                allowed = True
                break
            try:
                await guild.fetch_member(user_id)
            except discord.HTTPException:
                continue
            allowed = True
            break
        self._dm_members[user_id] = (time.monotonic(), allowed)
        return allowed

    async def _capture(self, message: discord.Message, reference: discord.Message | None) -> None:
        if reference is None:
            return
        answer = self._readable(message)
        if not is_capturable(answer):
            return
        if self.user is not None and reference.author.id == self.user.id:
            # The owner corrected the bot: the question is what the bot answered.
            source = "correction"
            asked = await self._resolve_reference(reference)
            question = self._readable(asked) if asked is not None else f"(Bot answered: {reference.content[:300]})"
        else:
            source = "reply"
            question = self._readable(reference)
        entry = self.memory.add(
            question,
            answer,
            source=source,
            guild_id=message.guild.id if message.guild else None,
            channel_id=message.channel.id,
            message_id=message.id,
        )
        if entry is not None:
            LOGGER.info("Remembered owner %s #%s", source, entry.id)

    async def _answer(self, message: discord.Message, reference: discord.Message | None) -> None:
        owner_id = self.config.owner_id
        asker_is_owner = message.author.id == owner_id
        guild_key = message.guild.id if message.guild else 0
        if not asker_is_owner and not self.rate_limiter.allow(message.author.id, guild_key):
            try:
                await message.add_reaction("⏳")
            except discord.HTTPException:
                pass
            return
        # The owner can always ask, so they can still test after the cap.
        if not asker_is_owner and self.spend.exhausted():
            LOGGER.warning("Daily budget of $%.2f used up; not answering %s", self.config.daily_budget_usd, message.id)
            await self._send(
                message,
                f"I've used up today's answer budget. Ask again tomorrow, or wait for {self.owner_name}.",
                ping_owner=False,
            )
            return

        question = await self._build_question(message, reference)
        if question is None:
            return
        source_url = (reference or message).jump_url
        poster = (
            (lambda channel, title, text: self._post_feature_request(message.guild, channel, title, text, source_url))
            if asker_is_owner and message.guild is not None
            else None
        )
        reader = (
            (lambda channel: self._read_channel_messages(message.guild, channel)) if message.guild is not None else None
        )
        try:
            async with message.channel.typing():
                answer = await answer_question(
                    question,
                    kb=self.kb,
                    memory=self.memory,
                    owner_name=self.owner_name,
                    model=self.config.model,
                    effort=self.config.effort,
                    on_cost=self.spend.add,
                    poster=poster,
                    reader=reader,
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            LOGGER.exception("Helper answer failed for message %s", message.id)
            text = (
                "The Claude request failed; check the logs."
                if asker_is_owner
                else f"I can't answer that right now. <@{owner_id}> will follow up."
            )
            await self._send(message, text, ping_owner=not asker_is_owner)
            return

        LOGGER.info(
            "Answered %s in %s: %s rounds, est=$%.4f, today=$%.4f, escalate=%s",
            message.author.id,
            message.channel.id,
            answer.rounds,
            answer.cost_usd,
            self.spend.spent(),
            answer.escalate,
        )
        text, ping_owner = render_answer(answer.text, owner_id=owner_id, asker_is_owner=asker_is_owner)
        await self._send(message, text, ping_owner=ping_owner)

    async def _build_question(self, message: discord.Message, reference: discord.Message | None) -> Question | None:
        text = self._readable(message)
        replied_to = None
        if reference is not None:
            replied_to = f"{reference.author.display_name}: {self._line_text(reference, _REPLIED_TO_CHARS)}"

        history: list[discord.Message] = []  # newest first
        try:
            async for msg in message.channel.history(limit=RECENT_MESSAGES, before=message):
                history.append(msg)
        except discord.HTTPException:
            LOGGER.warning("Could not read recent messages in %s", message.channel.id)
        recent: list[str] = []
        for msg in reversed(history):
            content = self._line_text(msg, _RECENT_MESSAGE_CHARS)
            if content:
                recent.append(f"[{msg.created_at.strftime('%H:%M')}] {msg.author.display_name}: {content}")

        sources = pick_sources(message, reference, history, now=message.created_at)
        if not text:
            if message.attachments:
                text = ATTACHMENT_QUESTION
            elif replied_to is not None:
                text = EMPTY_QUESTION
            elif sources:
                text = ATTACHMENT_QUESTION
            else:
                return None
        attachments = await load_attachments(sources) if sources else Attachments()
        if sources:
            LOGGER.info(
                "Attachments for %s: %s read, %s skipped %s",
                message.id,
                len(attachments.parts),
                len(attachments.notes),
                attachments.notes,
            )

        channel_name = getattr(message.channel, "name", None) or "direct message"
        return Question(
            text=text,
            asker=message.author.display_name,
            channel_name=channel_name,
            recent_messages=recent,
            server_history=self._server_history(message),
            replied_to=replied_to,
            attachments=attachments.parts,
            attachment_notes=attachments.notes,
        )

    def _server_history(self, message: discord.Message) -> str | None:
        if message.guild is None:
            return None
        # In a thread, the parent channel's summary is the relevant one.
        current_id = getattr(message.channel, "parent_id", None) or message.channel.id
        summaries = {channel.id: self.summaries.get(channel.id) for channel in message.guild.text_channels}
        return channel_summaries.format_server_summaries(current_id, summaries)

    async def _read_channel_messages(self, guild: discord.Guild, channel_name: str) -> str:
        target = find_channel(guild.text_channels, channel_name)
        if target is None:
            return _no_channel(channel_name, guild.text_channels)
        permissions = target.permissions_for(guild.me)
        if not permissions.view_channel or not permissions.read_message_history:
            return f"Missing read permissions in #{target.name}."

        lines: list[str] = []
        try:
            async for msg in target.history(limit=_READ_CHANNEL_MESSAGES):
                content = self._line_text(msg, _RECENT_MESSAGE_CHARS)
                if content:
                    stamp = msg.created_at.strftime("%Y-%m-%d %H:%M")
                    lines.append(f"[{stamp}] {msg.author.display_name}: {content}")
        except discord.HTTPException as exc:
            return f"Could not read #{target.name}: {exc}"
        if not lines:
            return f"#{target.name} has no readable messages."
        lines.reverse()
        return "\n".join(lines)

    async def _post_feature_request(
        self, guild: discord.Guild, channel_name: str, thread_title: str, text: str, source_url: str
    ) -> str:
        target = find_channel(guild.text_channels, channel_name)
        if target is None:
            return _no_channel(channel_name, guild.text_channels)
        permissions = target.permissions_for(guild.me)
        if not permissions.send_messages_in_threads or not permissions.create_public_threads:
            return f"Missing thread permissions in #{target.name}."

        title = thread_title.strip()[:100] or "Feature requests"
        title_key = title.lower()
        thread = next((t for t in target.threads if t.name.strip().lower() == title_key), None)
        if thread is None:
            try:
                async for archived in target.archived_threads(limit=50):
                    if archived.name.strip().lower() == title_key:
                        thread = archived
                        break
            except discord.HTTPException:
                pass
        if thread is None:
            thread = await target.create_thread(
                name=title, type=discord.ChannelType.public_thread, auto_archive_duration=10080
            )
        elif thread.archived:
            await thread.edit(archived=False)

        body = f"{text.strip()}\n\n(source: {source_url})"
        for chunk in split_for_discord(body):
            await thread.send(chunk, allowed_mentions=discord.AllowedMentions.none())
        return f"Posted to thread '{thread.name}' in #{target.name}: {thread.jump_url}"

    async def _send(self, message: discord.Message, text: str, *, ping_owner: bool) -> None:
        mentions = discord.AllowedMentions(
            everyone=False,
            roles=False,
            users=[discord.Object(id=self.config.owner_id)] if ping_owner else False,
            replied_user=False,
        )
        chunks = split_for_discord(text) or ["(empty answer)"]
        first, *rest = chunks
        try:
            await message.channel.send(
                first,
                reference=message.to_reference(fail_if_not_exists=False),
                mention_author=False,
                allowed_mentions=mentions,
            )
            for chunk in rest:
                await message.channel.send(chunk, allowed_mentions=mentions)
        except discord.HTTPException:
            LOGGER.exception("Could not send the helper answer in %s", message.channel.id)


# --- Slash commands ------------------------------------------------------


async def _reject_non_owner(interaction: discord.Interaction) -> bool:
    bot: HelperBot = interaction.client  # type: ignore[assignment]
    if interaction.user.id == bot.config.owner_id:
        return False
    await interaction.response.send_message(f"Only {bot.owner_name} can use this.", ephemeral=True)
    return True


async def _remember_as_answer(interaction: discord.Interaction, message: discord.Message) -> None:
    if await _reject_non_owner(interaction):
        return
    bot: HelperBot = interaction.client  # type: ignore[assignment]
    answer = bot._readable(message)
    reference = await bot._resolve_reference(message)
    question = bot._readable(reference) if reference is not None else ""
    entry = bot.memory.add(
        question,
        answer,
        source="manual",
        guild_id=interaction.guild_id,
        channel_id=message.channel.id,
        message_id=message.id,
    )
    text = f"Remembered as #{entry.id}." if entry else "Nothing saved: empty, or already remembered."
    await interaction.response.send_message(text, ephemeral=True)


class HelperCog(commands.Cog):
    def __init__(self, bot: HelperBot) -> None:
        self.bot = bot

    @app_commands.command(name="helper_status", description="Show what the helper knows and when it last synced.")
    async def helper_status(self, interaction: discord.Interaction) -> None:
        config = self.bot.config
        budget = f" of ${config.daily_budget_usd:.2f}" if config.daily_budget_usd else " (no cap)"
        summaries = f"on, {self.bot.summaries.count()} channel(s)" if config.openai_api_key else "off"
        panel_cog = self.bot.get_cog("LiveStatusCog")
        panel = panel_cog.status_line() if isinstance(panel_cog, LiveStatusCog) else "off"
        social_cog = self.bot.get_cog("SocialPanelCog")
        social = social_cog.status_line() if isinstance(social_cog, SocialPanelCog) else "off"
        lines = [
            f"**Model:** {config.model}, effort {config.effort}",
            f"**Spent today (est.):** ${self.bot.spend.spent():.2f}{budget}",
            *(f"- {line}" for line in self.bot.kb.status_lines()),
            f"**Memory:** {len(self.bot.memory)} answers",
            f"**Channel summaries:** {summaries}",
            f"**Overtime panel:** {panel}",
            f"**Social panel:** {social}",
        ]
        await interaction.response.send_message("\n".join(lines)[:1900], ephemeral=True)

    @app_commands.command(name="helper_refresh", description="Re-sync the GitHub repos now (owner only).")
    async def helper_refresh(self, interaction: discord.Interaction) -> None:
        if await _reject_non_owner(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        results = await self.bot.kb.sync_all()
        lines = [f"- {name}: {status}" for name, status in results.items()]
        await interaction.followup.send("\n".join(lines)[:1900] or "No repos configured.", ephemeral=True)

    @app_commands.command(name="remember", description="Save an answer the helper should reuse (owner only).")
    @app_commands.describe(question="The question, as people ask it", answer="Your answer")
    async def remember(self, interaction: discord.Interaction, question: str, answer: str) -> None:
        if await _reject_non_owner(interaction):
            return
        entry = self.bot.memory.add(question, answer, source="manual", guild_id=interaction.guild_id)
        text = f"Remembered as #{entry.id}." if entry else "Nothing saved: the answer is empty."
        await interaction.response.send_message(text, ephemeral=True)

    @app_commands.command(name="forget", description="Delete a remembered answer by its number (owner only).")
    async def forget(self, interaction: discord.Interaction, entry_id: int) -> None:
        if await _reject_non_owner(interaction):
            return
        removed = self.bot.memory.forget(entry_id)
        await interaction.response.send_message(
            f"Forgot #{entry_id}." if removed else f"No entry #{entry_id}.", ephemeral=True
        )

    @app_commands.command(name="memory_list", description="Show the newest remembered answers (owner only).")
    async def memory_list(self, interaction: discord.Interaction) -> None:
        if await _reject_non_owner(interaction):
            return
        entries = self.bot.memory.recent(10)
        text = format_entries(entries) if entries else "Nothing remembered yet."
        await interaction.response.send_message(text[:1900], ephemeral=True)


def run() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    config = HelperConfig.from_env()
    bot = HelperBot(config)
    bot.run(config.discord_token, log_handler=None)
