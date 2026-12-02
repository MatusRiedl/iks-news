"""Discord fakes shared by the helper panel tests: a channel with messages, and a clock."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import discord

GUILD_ID = 111
CHANNEL_ID = 222
NOW = 1_800_000_000.0


def http_error(cls: type[discord.HTTPException], status: int, code: int = 0) -> discord.HTTPException:
    return cls(MagicMock(status=status, reason="x"), {"code": code, "message": "error"})


def view_text(view: discord.ui.LayoutView) -> str:
    return "\n".join(item.content for item in view.walk_children() if isinstance(item, discord.ui.TextDisplay))


def container_of(view: discord.ui.LayoutView) -> discord.ui.Container:
    return next(item for item in view.children if isinstance(item, discord.ui.Container))


class FakePartial:
    def __init__(self, channel: "FakeChannel", message_id: int) -> None:
        self.channel, self.id = channel, message_id

    async def edit(self, **kwargs: Any) -> None:
        if self.channel.edit_hangs:  # discord.py sleeping through a long 429
            await asyncio.Event().wait()
        if self.channel.edit_error is not None:
            raise self.channel.edit_error
        if self.id not in self.channel.messages:
            raise http_error(discord.NotFound, 404)
        self.channel.messages[self.id] = kwargs["view"]
        self.channel.edits.append((self.id, kwargs["view"]))

    async def delete(self) -> None:
        if self.channel.messages.pop(self.id, None) is None:
            raise http_error(discord.NotFound, 404)
        self.channel.deleted.append(self.id)


class FakeChannel:
    def __init__(self, guild_id: int = GUILD_ID, name: str = "channel", channel_id: int = CHANNEL_ID) -> None:
        self.id = channel_id
        self.name = name
        self.guild = SimpleNamespace(id=guild_id)
        self.messages: dict[int, Any] = {}
        self.sent: list[discord.ui.LayoutView] = []
        self.sent_extras: list[dict[str, Any]] = []  # file and allowed_mentions of each post
        self.edits: list[tuple[int, discord.ui.LayoutView]] = []
        self.deleted: list[int] = []
        self.renames: list[str] = []
        self.edit_error: Exception | None = None
        self.edit_hangs = False
        self.send_error: Exception | None = None
        self.rename_error: Exception | None = None
        self._next_id = 1000

    async def send(self, *, view: discord.ui.LayoutView, **extras: Any) -> SimpleNamespace:
        if self.send_error is not None:
            raise self.send_error
        self._next_id += 1
        self.messages[self._next_id] = view
        self.sent.append(view)
        self.sent_extras.append(extras)
        return SimpleNamespace(id=self._next_id)

    async def edit(self, *, name: str, reason: str) -> None:  # a channel rename
        if self.rename_error is not None:
            raise self.rename_error
        self.renames.append(name)
        self.name = name

    def get_partial_message(self, message_id: int) -> FakePartial:
        return FakePartial(self, message_id)


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> float:
        return self.now
