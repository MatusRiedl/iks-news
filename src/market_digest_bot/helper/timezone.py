"""Time zone nicknames: `/tz`, `/custom` and `/clear` add or remove "(UTC+2)" on a member's nickname.

Nothing is stored. The offset lives in the nickname, so everyone sees it next to the name.
The bot's role needs Manage Nicknames and must sit above the members it renames.
"""
from __future__ import annotations

import logging
import re

import discord
from discord import app_commands
from discord.ext import commands

LOGGER = logging.getLogger("market_digest_bot.helper.timezone")

NICK_LIMIT = 32
_SUFFIX = re.compile(r"\s*\(UTC[+-]\d{1,2}(?::\d{2})?\)\s*$")
_CUSTOM = re.compile(r"^([+-])(\d{1,2})(?::([0-5]\d))?$")
_MAX_EAST = 14
_MAX_WEST = 12

# Discord allows at most 25 choices, so /tz covers -12..+12 and /custom covers the rest.
_CHOICES = [
    app_commands.Choice(name=f"UTC{hours:+d}" if hours else "UTC+0", value=f"{'-' if hours < 0 else '+'}{abs(hours)}")
    for hours in range(-12, 13)
]


def strip_offset(nick: str) -> str:
    """Remove a trailing "(UTC+2)" style suffix."""
    return _SUFFIX.sub("", nick).strip()


def parse_offset(text: str) -> str | None:
    """Normalise "+2", "-5", "+5:30" to "+2", "-5", "+5:30". None if invalid or out of range."""
    match = _CUSTOM.match(text.strip())
    if not match:
        return None
    sign, hours_text, minutes = match.groups()
    hours = int(hours_text)
    if hours > (_MAX_EAST if sign == "+" else _MAX_WEST):
        return None
    if hours == _MAX_EAST and minutes not in (None, "00"):
        return None
    if hours == 0 and not minutes:
        sign = "+"
    return f"{sign}{hours}" + (f":{minutes}" if minutes and minutes != "00" else "")


def build_nick(base: str, offset: str) -> str:
    """"Name (UTC+2)", with the name shortened so the result fits Discord's 32 character limit."""
    suffix = f" (UTC{offset})"
    name = strip_offset(base)[: NICK_LIMIT - len(suffix)].rstrip()
    return f"{name}{suffix}".strip()


class TimezoneCog(commands.Cog):
    @staticmethod
    async def _apply(interaction: discord.Interaction, nick: str | None, done: str) -> None:
        member = interaction.user
        if not isinstance(member, discord.Member):
            await interaction.response.send_message("This only works inside a server.", ephemeral=True)
            return
        try:
            await member.edit(nick=nick, reason="Time zone nickname set by the member")
        except discord.Forbidden:
            await interaction.response.send_message(
                "I can't change your nickname. Discord never lets bots rename the server owner or admins, "
                "and my role has to be above yours with Manage Nicknames turned on.",
                ephemeral=True,
            )
            return
        except discord.HTTPException as exc:
            LOGGER.warning("Nickname change failed for %s: %s", member.id, exc)
            await interaction.response.send_message("Discord refused the change. Try again in a moment.", ephemeral=True)
            return
        await interaction.response.send_message(done, ephemeral=True)

    @app_commands.command(name="tz", description="Add your time zone to your nickname, for example (UTC+2).")
    @app_commands.guild_only()
    @app_commands.describe(offset="Your offset from UTC. Half-hour zones: use /custom.")
    @app_commands.choices(offset=_CHOICES)
    async def tz(self, interaction: discord.Interaction, offset: app_commands.Choice[str]) -> None:
        await self._set(interaction, offset.value)

    @app_commands.command(name="custom", description="Add a custom UTC offset to your nickname, like +5:30 or -3:30.")
    @app_commands.guild_only()
    @app_commands.describe(offset="For example +5:30, -3:30 or +13")
    async def custom(self, interaction: discord.Interaction, offset: str) -> None:
        parsed = parse_offset(offset)
        if parsed is None:
            await interaction.response.send_message(
                "That doesn't look right. Use a sign, hours and optional minutes: +5:30, -3:30, +13 (from -12 to +14).",
                ephemeral=True,
            )
            return
        await self._set(interaction, parsed)

    async def _set(self, interaction: discord.Interaction, offset: str) -> None:
        member = interaction.user
        base = getattr(member, "nick", None) or getattr(member, "display_name", "") or member.name
        nick = build_nick(base, offset)
        await self._apply(interaction, nick, f"Your nickname is now **{nick}**.")

    @app_commands.command(name="clear", description="Remove the time zone from your nickname.")
    @app_commands.guild_only()
    async def clear(self, interaction: discord.Interaction) -> None:
        current = getattr(interaction.user, "nick", None)
        if not current or strip_offset(current) == current:
            await interaction.response.send_message("Your nickname has no time zone on it.", ephemeral=True)
            return
        await self._apply(interaction, strip_offset(current) or None, "Time zone removed from your nickname.")
