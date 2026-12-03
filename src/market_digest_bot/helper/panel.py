"""One message in a channel that the bot keeps up to date: a Discord layout card (components v2).

`Panel` is what the card shows and `build_view` turns it into the view. `PanelMessage` puts the view in the
channel: it edits the message in place, and posts it again when that is not possible (the message is gone,
it has an older format, or Discord refuses edits to messages older than an hour). The old message is deleted
only after the new post worked, so the channel is never left empty.

Used by the Overtime server panel (`live_status.py`) and the social panel (`social/cog.py`).
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Protocol

import discord

# Discord limits edits to messages older than an hour (error 30046). After one, the panel is posted
# again (a new message is editable) and the caller can refresh less often until `slow_until`.
OLD_MESSAGE_EDIT_LIMIT = 30046
SLOW_FOR_SECONDS = 3600
# discord.py sleeps through a 429 and retries before it raises, so an edit stuck this long is rate limited
# (most likely the old-message edit limit). It is cancelled and handled like error 30046.
EDIT_TIMEOUT_SECONDS = 30.0


@dataclass(frozen=True, slots=True)
class Panel:
    """What the message shows: sections split by dividers (each one or more text parts, spaced apart
    without a divider), an optional picture (an https URL that stays valid), link buttons as (label, url)
    in one row, and a footer."""

    colour: int
    blocks: tuple[tuple[str, ...], ...]
    buttons: tuple[tuple[str, str], ...]
    footer: str
    image: str | None = None

    def text_length(self) -> int:
        return sum(len(part) for block in self.blocks for part in block) + len(self.footer)


def build_view(panel: Panel) -> discord.ui.LayoutView:
    """The layout card for a panel. Only link buttons, so the view never needs a callback."""
    view = discord.ui.LayoutView(timeout=None)
    container = discord.ui.Container(accent_colour=panel.colour)
    for index, block in enumerate(panel.blocks):
        if index:
            container.add_item(discord.ui.Separator(spacing=discord.SeparatorSpacing.large))
        for part_index, part in enumerate(block):
            if part_index:
                container.add_item(discord.ui.Separator(visible=False, spacing=discord.SeparatorSpacing.large))
            container.add_item(discord.ui.TextDisplay(part))
    if panel.image:
        container.add_item(discord.ui.MediaGallery(discord.MediaGalleryItem(panel.image)))
    if panel.buttons:
        container.add_item(
            discord.ui.ActionRow(
                *(discord.ui.Button(style=discord.ButtonStyle.link, label=label, url=url)
                  for label, url in panel.buttons)
            )
        )
    container.add_item(discord.ui.TextDisplay(panel.footer))
    view.add_item(container)
    return view


class MessageSlot(Protocol):
    """The saved message a panel lives in: its id and the format it was posted with."""

    message_id: int | None
    layout: int


class PanelMessage:
    """Keeps a panel's view in one message of `channel_id` (see the module docstring)."""

    def __init__(
        self,
        *,
        name: str,
        layout: int,
        channel_id: int,
        logger: logging.Logger,
        save: Callable[[], Awaitable[None]],
        disable: Callable[[str], None],
    ) -> None:
        self.name = name  # for log lines, e.g. "Overtime panel"
        self.layout = layout
        self.channel_id = channel_id
        self._logger = logger
        self._save = save  # saves the slot after a new post, before the old message is deleted
        self._disable = disable  # called on a permission error: only the owner can fix the channel
        self.error: str | None = None  # the last failed edit or post, cleared by the next success
        self.slow_until = 0.0

    async def publish(self, channel: Any, view: discord.ui.LayoutView, slot: MessageSlot, now: float) -> bool:
        name, title = self.name, self.name[:1].upper() + self.name[1:]
        current = slot.message_id if slot.layout == self.layout else None
        if current is not None:
            try:
                await asyncio.wait_for(channel.get_partial_message(current).edit(view=view), EDIT_TIMEOUT_SECONDS)
                self.error = None
                return True
            except TimeoutError:
                self._logger.warning("Editing the %s took over %.0f s (rate limited); posting it again",
                                     name, EDIT_TIMEOUT_SECONDS)
                self.slow_until = now + SLOW_FOR_SECONDS
            except discord.NotFound:
                self._logger.info("%s message %s is gone; posting a new one", title, current)
                slot.message_id = None
            except discord.Forbidden as exc:
                self._disable(f"no permission to edit in channel {self.channel_id} ({exc.text or exc.status})")
                return False
            except discord.HTTPException as exc:
                if exc.code != OLD_MESSAGE_EDIT_LIMIT:
                    self.error = f"edit failed: HTTP {exc.status}"
                    self._logger.warning("Could not edit the %s: %s", name, exc)
                    return False
                self._logger.warning("Discord limits edits to the old %s; posting it again", name)
                self.slow_until = now + SLOW_FOR_SECONDS
        # A new post: the first one, a deleted message, an older format or Discord's edit limit.
        old = slot.message_id
        try:
            message = await channel.send(view=view)
        except discord.Forbidden as exc:
            self._disable(f"no permission to post in channel {self.channel_id} ({exc.text or exc.status})")
            return False
        except discord.HTTPException as exc:
            self.error = f"post failed: HTTP {exc.status}"
            self._logger.warning("Could not post the %s: %s", name, exc)
            return False
        self.error = None
        slot.message_id, slot.layout = message.id, self.layout
        await self._save()
        if old is not None and old != message.id:
            try:  # deleted only after the new post worked, so the channel is never left empty
                await channel.get_partial_message(old).delete()
            except discord.NotFound:
                pass
            except discord.HTTPException as exc:
                self._logger.warning("Could not delete the old %s %s: %s", name, old, exc)
        return True
