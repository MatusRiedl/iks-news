"""Daily per-channel context summaries for the news bot.

A bot class mixes this in ahead of `commands.Bot` and provides:
- `config.data_dir`
- `_context_api_key()`: the OpenAI key for the summarizer, or None to disable it
- `_context_channel_ids()`: the channels to summarize

It must start `_context_update_task` in `setup_hook` and cancel it in `close`.
"""
from __future__ import annotations

import asyncio
import datetime as _dt
import logging
import os
import re
from datetime import UTC, date, datetime, timedelta

import discord
from discord.ext import tasks

from . import channel_context as _channel_context
from .context_summarizer import build_channel_context_summary, generate_member_profiles

LOGGER = logging.getLogger("market_digest_bot")


class ContextRefreshMixin:
    def _context_api_key(self) -> str | None:
        raise NotImplementedError

    async def _context_channel_ids(self) -> set[int]:
        raise NotImplementedError

    def _channels_with_context(self) -> set[int]:
        """Channels that already have stored summaries."""
        found: set[int] = set()
        context_dir = self.config.data_dir / "channel_context"
        if context_dir.exists():
            for f in context_dir.glob("*.json"):
                try:
                    cid = int(f.stem)
                    ctx = _channel_context.load_context(self.config.data_dir, cid)
                    if ctx.daily_summaries or ctx.weekly_summaries or ctx.monthly_summaries:
                        found.add(cid)
                except ValueError:
                    pass
        return found

    @tasks.loop(time=_dt.time(hour=4, tzinfo=_dt.timezone.utc))
    async def _context_update_task(self) -> None:
        # An exception escaping a tasks.loop body stops the loop for good.
        try:
            await self._run_context_refresh()
        except Exception:  # noqa: BLE001
            LOGGER.exception("Daily context refresh failed")

    @_context_update_task.before_loop
    async def before_context_update_task(self) -> None:
        await self.wait_until_ready()
        try:
            await self._maybe_catchup_context()
        except Exception:  # noqa: BLE001
            LOGGER.exception("Boot-up context catch-up failed")

    async def _maybe_catchup_context(self) -> None:
        if not self._context_api_key():
            return
        yesterday = (datetime.now(UTC) - timedelta(days=1)).date()
        context_dir = self.config.data_dir / "channel_context"
        needs_catchup = False
        if context_dir.exists():
            for f in context_dir.glob("*.json"):
                try:
                    ctx = _channel_context.load_context(self.config.data_dir, int(f.stem))
                    if yesterday.isoformat() not in ctx.daily_summaries:
                        needs_catchup = True
                        break
                except ValueError:
                    pass
        if needs_catchup:
            LOGGER.info("Boot-up catch-up: yesterday's context missing, running refresh")
            await self._run_context_refresh()

    async def _run_context_refresh(self) -> None:
        api_key = self._context_api_key()
        if not api_key:
            return

        now_utc = datetime.now(UTC)
        today = now_utc.date()
        yesterday = today - timedelta(days=1)
        do_weekly = yesterday.weekday() == 6       # yesterday was Sunday
        do_monthly = today.day == 1                # it's the 1st — summarize last month
        do_yearly = today.month == 1 and today.day == 1

        active = await self._context_channel_ids()

        LOGGER.info(
            "Daily context refresh: %d channels, yesterday=%s, weekly=%s, monthly=%s, yearly=%s",
            len(active), yesterday, do_weekly, do_monthly, do_yearly,
        )

        for channel_id in active:
            try:
                msgs = await self._fetch_yesterday_messages(channel_id, yesterday)
                await build_channel_context_summary(
                    channel_id,
                    self.config.data_dir,
                    msgs,
                    api_key,
                    yesterday_date=yesterday,
                    do_weekly_rollup=do_weekly,
                    do_monthly_rollup=do_monthly,
                    do_yearly_rollup=do_yearly,
                )
                LOGGER.info("Context refreshed for channel %s", channel_id)
            except Exception:
                LOGGER.exception("Context refresh failed for channel %s", channel_id)
            await asyncio.sleep(2)

        # Profiles describe real members, so they stay off unless the operator opts in.
        profiles_enabled = os.getenv("MEMBER_PROFILES_ENABLED", "").strip().lower() in {"1", "true", "yes", "on"}
        if do_monthly and profiles_enabled:
            for channel_id in active:
                try:
                    ctx = _channel_context.load_context(self.config.data_dir, channel_id)
                    if ctx.daily_summaries or ctx.weekly_summaries:
                        ctx.member_profiles = await generate_member_profiles(
                            ctx.weekly_summaries,
                            ctx.daily_summaries,
                            api_key,
                            monthly_summaries=ctx.monthly_summaries,
                        )
                        ctx.member_profiles_generated_at = datetime.now(UTC).isoformat()
                        _channel_context.save_context(self.config.data_dir, channel_id, ctx)
                except Exception:
                    LOGGER.exception("Member profile refresh failed for channel %s", channel_id)
                await asyncio.sleep(2)

    async def _fetch_yesterday_messages(self, channel_id: int, yesterday: date) -> list[dict]:
        discord_channel = self.get_channel(channel_id)
        if discord_channel is None:
            try:
                discord_channel = await self.fetch_channel(channel_id)
            except (discord.NotFound, discord.Forbidden):
                LOGGER.warning("Context fetch: channel %s not found or forbidden", channel_id)
                return []

        yesterday_start = datetime(
            yesterday.year, yesterday.month, yesterday.day, tzinfo=UTC
        )
        today_start = yesterday_start + timedelta(days=1)

        messages: list[dict] = []
        async for msg in discord_channel.history(
            limit=500,
            after=yesterday_start,
            before=today_start,
            oldest_first=True,
        ):
            if msg.author.bot and msg.author != self.user:
                continue
            content = re.sub(r"<@!?\d+>", "", msg.content).strip()
            if not content:
                continue
            ts = msg.created_at if msg.created_at.tzinfo else msg.created_at.replace(tzinfo=UTC)
            messages.append({
                "author": msg.author.display_name,
                "author_id": str(msg.author.id),
                "timestamp": ts.isoformat(),
                "content": content,
            })
        return messages
