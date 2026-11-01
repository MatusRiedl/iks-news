"""
Discord Channel History Scraper
--------------------------------
Downloads all messages from every text channel in a guild and saves them
to a single JSON file.  Handles Discord rate-limits automatically — just
let it run; it will pause and resume on its own.

Usage
-----
    python scripts/scrape_history.py --guild <GUILD_ID> [--output history.json] [--after "2024-01-01"] [--channel <CHANNEL_ID>]

Arguments
---------
  --guild     (required) Discord server/guild ID to scrape.
  --output    Path for the output JSON file.  Default: data/history_<guild_id>.json
  --after     Only fetch messages after this date (ISO format: YYYY-MM-DD).
              Useful for incremental updates.
  --channel   Scrape only this channel ID instead of all channels.

The bot token is read from the DISCORD_TOKEN environment variable (or .env file).

Output format
-------------
The output is a JSON object keyed by channel ID:
{
  "123456789": {
    "name": "general",
    "messages": [
      {"id": "...", "author": "username", "timestamp": "2024-01-15T10:30:00+00:00", "content": "..."},
      ...
    ]
  },
  ...
}
Messages within each channel are ordered oldest-first.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from datetime import datetime, timezone
from pathlib import Path

import discord
from dotenv import load_dotenv
import os

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s: %(message)s",
)
LOGGER = logging.getLogger("scraper")


async def scrape_channel(
    channel: discord.TextChannel,
    after: datetime | None,
) -> list[dict]:
    """Fetch all messages from a single channel, oldest-first."""
    messages = []
    fetched = 0

    async for msg in channel.history(limit=None, after=after, oldest_first=True):
        messages.append({
            "id": str(msg.id),
            "author": str(msg.author),
            "author_id": str(msg.author.id),
            "timestamp": msg.created_at.isoformat(),
            "content": msg.content,
            "attachments": [a.url for a in msg.attachments],
        })
        fetched += 1
        if fetched % 500 == 0:
            LOGGER.info("  %s — fetched %d messages so far…", channel.name, fetched)

    return messages


async def run(
    token: str,
    guild_id: int,
    output_path: Path,
    after: datetime | None,
    only_channel_id: int | None,
) -> None:
    intents = discord.Intents.default()
    intents.message_content = True
    client = discord.Client(intents=intents)

    result: dict[str, dict] = {}

    @client.event
    async def on_ready() -> None:
        nonlocal result
        LOGGER.info("Logged in as %s", client.user)
        guild = client.get_guild(guild_id)
        if guild is None:
            LOGGER.error("Guild %d not found — check the ID and that the bot is a member.", guild_id)
            await client.close()
            return

        channels_to_scrape: list[discord.TextChannel] = []
        for ch in guild.text_channels:
            if only_channel_id is not None and ch.id != only_channel_id:
                continue
            perms = ch.permissions_for(guild.me)
            if perms.read_messages and perms.read_message_history:
                channels_to_scrape.append(ch)
            else:
                LOGGER.warning("Skipping #%s — missing read permissions.", ch.name)

        LOGGER.info(
            "Scraping %d channel(s) in '%s'%s",
            len(channels_to_scrape),
            guild.name,
            f" (after {after.date()})" if after else "",
        )

        for channel in channels_to_scrape:
            LOGGER.info("Fetching #%s …", channel.name)
            try:
                msgs = await scrape_channel(channel, after=after)
            except discord.Forbidden:
                LOGGER.warning("Skipping #%s — access denied mid-fetch.", channel.name)
                continue
            except Exception:
                LOGGER.exception("Failed to fetch #%s", channel.name)
                continue

            result[str(channel.id)] = {
                "name": channel.name,
                "topic": channel.topic or "",
                "messages": msgs,
            }
            LOGGER.info("  #%s — %d messages saved.", channel.name, len(msgs))

        # Merge into existing file if it exists (for incremental updates)
        if output_path.exists():
            try:
                existing = json.loads(output_path.read_text(encoding="utf-8"))
                for channel_id, data in result.items():
                    if channel_id in existing:
                        # Append new messages, deduplicate by id
                        seen_ids = {m["id"] for m in existing[channel_id]["messages"]}
                        new_msgs = [m for m in data["messages"] if m["id"] not in seen_ids]
                        existing[channel_id]["messages"].extend(new_msgs)
                        LOGGER.info(
                            "  #%s — merged %d new messages into existing file.",
                            data["name"],
                            len(new_msgs),
                        )
                    else:
                        existing[channel_id] = data
                result = existing
            except Exception:
                LOGGER.warning("Could not merge with existing file — overwriting.")

        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")

        total_messages = sum(len(d["messages"]) for d in result.values())
        LOGGER.info(
            "Done. %d total messages across %d channels → %s",
            total_messages,
            len(result),
            output_path,
        )
        await client.close()

    await client.start(token)


def main() -> None:
    load_dotenv()
    token = os.getenv("DISCORD_TOKEN", "").strip()
    if not token:
        LOGGER.error("DISCORD_TOKEN not set in environment or .env file.")
        sys.exit(1)

    parser = argparse.ArgumentParser(description="Download Discord channel history to JSON.")
    parser.add_argument("--guild", type=int, required=True, help="Guild (server) ID to scrape.")
    parser.add_argument("--output", type=Path, default=None, help="Output JSON file path.")
    parser.add_argument(
        "--after",
        type=str,
        default=None,
        help="Only fetch messages after this date, e.g. 2024-01-01.",
    )
    parser.add_argument("--channel", type=int, default=None, help="Scrape only this channel ID.")
    args = parser.parse_args()

    output_path: Path = args.output or Path("data") / f"history_{args.guild}.json"

    after_dt: datetime | None = None
    if args.after:
        try:
            after_dt = datetime.fromisoformat(args.after).replace(tzinfo=timezone.utc)
        except ValueError:
            LOGGER.error("--after must be ISO format, e.g. 2024-01-01")
            sys.exit(1)

    asyncio.run(run(
        token=token,
        guild_id=args.guild,
        output_path=output_path,
        after=after_dt,
        only_channel_id=args.channel,
    ))


if __name__ == "__main__":
    main()
