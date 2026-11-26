"""Overtime server panel: one message in a read-only channel, kept up to date from the server's public API.

The message is one Discord layout card (components v2): a status header, live games with open lobbies,
recent results and the leaderboard, split by dividers, with a link button to the full leaderboard. It is
edited when what it shows changes and at least every REFRESH_SECONDS, so "updated …" stays current.
Times are Discord timestamps (`<t:…:R>`), which count up in each reader's client without edits.

Optional extras (HELPER_STATUS_EXTRAS): the bot's presence shows the live counts, and the channel
name's leading dot (🟢 🟠 🔴) follows the status.

Off unless HELPER_STATUS_CHANNEL_ID and HELPER_OVERTIME_URL are set (see helper/config.py).
Only public routes are read, so no server credentials are needed.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

import discord
import httpx
from discord import app_commands
from discord.ext import commands, tasks

from ..storage import atomic_write_json

if TYPE_CHECKING:
    from .bot import HelperBot

LOGGER = logging.getLogger("market_digest_bot.helper.live_status")

REQUEST_TIMEOUT_SECONDS = 10.0
# The message is edited at least this often, so "updated <t:R>" never looks stale.
REFRESH_SECONDS = 60
_REFRESH_SLACK = 5
# Discord limits edits to messages older than an hour (error 30046). After one, the panel is posted
# again (a new message is editable) and refreshes less often for a while.
OLD_MESSAGE_EDIT_LIMIT = 30046
SLOW_REFRESH_SECONDS = 600
SLOW_FOR_SECONDS = 3600
# discord.py sleeps through a 429 and retries before it raises, so an edit stuck this long is rate limited
# (most likely the old-message edit limit). It is cancelled and handled like error 30046.
EDIT_TIMEOUT_SECONDS = 30.0
DOWN_AFTER_FAILURES = 2
BOARD_SIZE = 10
LIST_CAP = 5
RESULTS_SHOWN = 3
# Enough history for "games played today" on a busy day; the server allows up to 200.
HISTORY_LIMIT = 100
NAME_CAP = 24
# Players shown per side; the rest become "+N", so a 6v6 Chel game stays one line.
SIDE_SHOWN = 3
# Discord allows 4000 characters of text in one layout message; the rest is headroom.
TEXT_BUDGET = 3800
# Bumped when the message format changes: an older panel is replaced by a new post.
LAYOUT_VERSION = 3
# Discord allows 2 channel renames per 10 minutes.
RENAME_GAP_SECONDS = 330
_SOURCES = ("board", "lobbies", "history")
_USER_AGENT = "iks-news-helper-bot"

STATE_UNKNOWN, STATE_UP, STATE_PARTIAL, STATE_DOWN = "unknown", "up", "partial", "down"
_STATE_LABELS = {
    STATE_UNKNOWN: "⚪ Checking…",
    STATE_UP: "🟢 Online",
    STATE_PARTIAL: "🟠 Partly answering",
    STATE_DOWN: "🔴 Unreachable",
}
_HEADERS = {
    STATE_UNKNOWN: "⚪ Checking Overtime…",
    STATE_UP: "🟢 Overtime is online",
    STATE_PARTIAL: "🟠 Overtime is partly answering",
    STATE_DOWN: "🔴 Overtime is unreachable",
}
_COLOURS = {STATE_UNKNOWN: 0x80848E, STATE_UP: 0x23A55A, STATE_PARTIAL: 0xF0B232, STATE_DOWN: 0xF23F43}
_DOTS = {STATE_UP: "🟢", STATE_PARTIAL: "🟠", STATE_DOWN: "🔴"}
_DOT_PREFIX = re.compile("^(?:🟢|🟠|🔴|⚪)")
_MEDALS = {1: "🥇", 2: "🥈", 3: "🥉"}
_KEYCAPS = {4: "4️⃣", 5: "5️⃣", 6: "6️⃣", 7: "7️⃣", 8: "8️⃣", 9: "9️⃣", 10: "🔟"}
_MODE_LABELS = {
    "versus": "Versus",
    "shootout": "Shootout",
    "threes": "3-on-3",
    # World of Chel modes (overtime_core/rules.py on the server).
    "chel_dropin": "Chel Drop-in",
    "chel_dropin3": "Chel Drop-in 3v3",
    "chel_gm3on3": "Chel GM 3v3",
    "chel_club": "Chel Club",
    "chel_club3": "Chel Club 3v3",
    "chel_playoffs": "Chel Playoffs",
    "chel_playoffs3": "Chel Playoffs 3v3",
    "chel_ones": "Chel Ones",
    "chel_proam": "Chel Pro-Am",
    "chel_otp": "Chel OTP",
}
# A label that already names the team size gets no "2v2" suffix.
_HAS_SIZE = re.compile(r"\d+(?:v|-on-)\d+")
# Match results that count as a game played (the server's resolve() statuses).
_PLAYED = frozenset(("confirmed", "disputed", "waiting"))
_HIGHLIGHT_ICONS = {"climber": "📈", "streak": "🔥", "upset": "💥", "active": "🏃"}
# The Overtime app shows only the period length and the game style of a match's rules.
_RULE_STYLES = ("Arcade", "Traditional", "Competitive", "Full sim")
_RULE_MINUTES = re.compile(r"\d+ min")


# --- Server API ------------------------------------------------------------


class OvertimeClient:
    """The three public routes the panel reads. Each call raises on any failure."""

    def __init__(self, base_url: str, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._client = httpx.AsyncClient(
            base_url=base_url,
            timeout=REQUEST_TIMEOUT_SECONDS,
            follow_redirects=True,
            headers={"User-Agent": _USER_AGENT, "Accept": "application/json"},
            transport=transport,
        )

    async def board(self) -> dict[str, Any]:
        response = await self._client.get("/api/board")
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict):
            raise ValueError("board is not a JSON object")
        return data

    async def lobbies(self) -> list[dict[str, Any]]:
        response = await self._client.get("/api/lobbies/all")
        response.raise_for_status()
        rows = response.json().get("lobbies")
        if not isinstance(rows, list):
            raise ValueError("lobbies is not a list")
        return [row for row in rows if isinstance(row, dict)]

    async def history(self) -> list[dict[str, Any]]:
        """The latest matches, newest first. A match on the ice now carries `live` = seconds of play."""
        response = await self._client.post("/api/history", json={"limit": HISTORY_LIMIT, "teams": True})
        response.raise_for_status()
        matches = response.json().get("matches")
        if not isinstance(matches, list):
            raise ValueError("history matches is not a list")
        return [m for m in matches if isinstance(m, dict)]

    async def aclose(self) -> None:
        await self._client.aclose()


def is_live(match: dict[str, Any]) -> bool:
    return isinstance(match.get("live"), (int, float))


# --- Turning API rows into stable display rows ------------------------------
# Rows keep raw names; they are escaped when rendered.


@dataclass(frozen=True, slots=True)
class LiveGame:
    sides: tuple[tuple[str, ...], ...]
    mode: str
    rules: str
    started: int


@dataclass(frozen=True, slots=True)
class OpenLobby:
    host: str
    mode: str
    seats: str
    code: str
    opened: int
    players: int = 0  # humans in the lobby, host included


@dataclass(frozen=True, slots=True)
class Result:
    winners: tuple[str, ...]
    losers: tuple[str, ...]
    score: str
    mode: str
    teams: str
    deltas: str
    left: str  # who quit a forfeited game, else ""
    finished: int


_MARKDOWN = re.compile(r"([\\*_`~|>#\-\[\]()])")


def _escape(text: str) -> str:
    """Discord markdown escaped (discord.utils' version warns on Python 3.13)."""
    return _MARKDOWN.sub(r"\\\1", text)


def _name(value: Any) -> str:
    """A name capped at NAME_CAP characters, escaped."""
    text = str(value or "").strip() or "?"
    if len(text) > NAME_CAP:
        text = text[: NAME_CAP - 1] + "…"
    return _escape(text)


def _side(names: tuple[str, ...]) -> str:
    """'A & B & C', or 'A & B & C +3' for a bigger side."""
    shown = " & ".join(_name(n) for n in names[:SIDE_SHOWN]) or "?"
    hidden = len(names) - SIDE_SHOWN
    return f"{shown} +{hidden}" if hidden > 0 else shown


def mode_label(mode: Any, sides: tuple[tuple[Any, ...], ...] = ()) -> str:
    """'Versus', 'Shootout', '3-on-3', 'Chel Drop-in 3v3'; a team game adds its size ('Versus 2v2')
    unless the label already has one."""
    raw = str(mode or "versus").strip()
    label = _MODE_LABELS.get(raw) or raw.replace("_", " ").capitalize() or "Game"
    if len(sides) == 2 and any(len(side) > 1 for side in sides) and not _HAS_SIZE.search(label):
        label += f" {len(sides[0])}v{len(sides[1])}"
    return label


def short_rules(text: Any) -> str:
    """'4 min · Competitive': the period length and game style only, as the Overtime app shows them."""
    parts = [p for p in str(text or "").split(" · ") if _RULE_MINUTES.fullmatch(p) or p in _RULE_STYLES]
    return " · ".join(parts)


def match_sides(match: dict[str, Any]) -> tuple[tuple[str, ...], ...]:
    """Raw player names per side. Team matches carry a `side` on each player; in a pair match
    each player is a side. Players who left are skipped."""
    players = [p for p in match.get("players") or [] if isinstance(p, dict) and not p.get("left")]
    if any("side" in p for p in players):
        sides: dict[int, list[str]] = {}
        for p in players:
            sides.setdefault(int(p.get("side") or 0), []).append(str(p.get("name") or "?"))
        return tuple(tuple(names) for _, names in sorted(sides.items()))
    return tuple((str(p.get("name") or "?"),) for p in players)


def live_games(matches: list[dict[str, Any]], started: dict[int, int], now: float) -> list[LiveGame]:
    """Display rows for live matches. `started` remembers each match's start the first time it is
    seen, so the rounding of `now - live` doesn't change the panel on every tick. Mutated in place."""
    seen: set[int] = set()
    rows = []
    for match in matches:
        match_id = match.get("id")
        if not is_live(match) or not isinstance(match_id, int):
            continue
        seen.add(match_id)
        if match_id not in started:
            started[match_id] = int(round(now - float(match["live"])))
        sides = match_sides(match)
        rows.append(LiveGame(sides, mode_label(match.get("mode"), sides), short_rules(match.get("rules")),
                             started[match_id]))
    for gone in set(started) - seen:
        del started[gone]
    return sorted(rows, key=lambda row: row.started)


def open_lobbies(rows: list[dict[str, Any]], opened: dict[str, int], now: float) -> list[OpenLobby]:
    """Display rows for open lobbies, with each lobby's opening time remembered by code. Mutated in place."""
    seen: set[str] = set()
    lobbies = []
    for row in rows:
        code = str(row.get("code") or "").strip()
        age = float(row.get("age") or 0)
        if code:
            seen.add(code)
            if code not in opened:
                opened[code] = int(round(now - age))
            when = opened[code]
        else:
            when = int(round((now - age) / 60) * 60)
        players, cap = row.get("players"), row.get("cap")
        seats = f"{players}/{cap}" if isinstance(players, int) and isinstance(cap, int) else str(players or "?")
        count = players if isinstance(players, int) and players > 0 else 0
        lobbies.append(OpenLobby(str(row.get("host") or "?"), mode_label(row.get("mode")), seats, code, when, count))
    for gone in set(opened) - seen:
        del opened[gone]
    return sorted(lobbies, key=lambda lobby: lobby.opened)


def _single(values: list[Any]) -> Any:
    """The one value every player of a side shares, else None."""
    distinct = set(values)
    return distinct.pop() if len(distinct) == 1 else None


def _result(match: dict[str, Any]) -> Result | None:
    """A confirmed two-sided match as a display row, or None for any other shape."""
    result = match.get("result")
    if not isinstance(result, dict) or result.get("status") != "confirmed":
        return None
    names = {p.get("pid"): str(p.get("name") or "?") for p in match.get("players") or [] if isinstance(p, dict)}
    scores, teams = result.get("scores") or {}, result.get("teams") or {}
    deltas = match.get("deltas") or {}
    sides = result.get("sides")
    if isinstance(sides, list) and sides:  # team match
        if len(sides) != 2 or not all(isinstance(s, dict) and isinstance(s.get("score"), int) for s in sides):
            return None
        if [bool(s.get("won")) for s in sides].count(True) != 1:
            return None
        won, lost = sorted(sides, key=lambda s: not s.get("won"))
        win_pids, lose_pids = list(won.get("pids") or []), list(lost.get("pids") or [])
        win_score, lose_score = won["score"], lost["score"]
    else:
        pids = [pid for pid in names if isinstance(scores.get(pid), int)]
        winner = result.get("winner")
        if len(pids) != 2 or winner not in pids:
            return None
        loser = next(pid for pid in pids if pid != winner)
        win_pids, lose_pids = [winner], [loser]
        win_score, lose_score = scores[winner], scores[loser]
    if not win_pids or not lose_pids:
        return None

    win_team, lose_team = _single([teams.get(p) for p in win_pids]), _single([teams.get(p) for p in lose_pids])
    win_delta, lose_delta = _single([deltas.get(p) for p in win_pids]), _single([deltas.get(p) for p in lose_pids])
    team_text = f"{win_team} vs {lose_team}" if win_team and lose_team else ""
    delta_text = (
        f"{win_delta:+d} / {lose_delta:+d}".replace("-", "−")
        if isinstance(win_delta, int) and isinstance(lose_delta, int)
        else ""
    )
    left = names.get(result.get("left"), "") if result.get("forfeit") else ""
    claims = match.get("claims") or {}
    reported = [c.get("at") for c in claims.values() if isinstance(c, dict) and isinstance(c.get("at"), (int, float))]
    started = match.get("started")
    finished = max(reported) if reported else started if isinstance(started, (int, float)) else 0
    win_names = tuple(names.get(p, "?") for p in win_pids)
    lose_names = tuple(names.get(p, "?") for p in lose_pids)
    return Result(
        win_names, lose_names, f"{win_score}–{lose_score}", mode_label(match.get("mode"), (win_names, lose_names)),
        team_text, delta_text, left, int(finished),
    )


def recent_results(matches: list[dict[str, Any]], limit: int = RESULTS_SHOWN) -> list[Result]:
    """The latest confirmed results, newest first."""
    rows = [row for row in (_result(m) for m in matches if not is_live(m)) if row is not None]
    return sorted(rows, key=lambda row: row.finished, reverse=True)[:limit]


def games_today(
    matches: list[dict[str, Any]], now: float, zone: ZoneInfo, limit: int = HISTORY_LIMIT
) -> tuple[int, bool]:
    """(games played since local midnight, capped). Capped means the history response was full and even its
    oldest match is from today, so there were more."""
    midnight = datetime.fromtimestamp(now, zone).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    count = 0
    starts = []
    for match in matches:
        started = match.get("started")
        if not isinstance(started, (int, float)):
            continue
        starts.append(started)
        result = match.get("result")
        if started >= midnight and not is_live(match) and isinstance(result, dict) and result.get("status") in _PLAYED:
            count += 1
    return count, len(matches) >= limit and bool(starts) and min(starts) >= midnight


def online_count(games: list[LiveGame], lobbies: list[OpenLobby]) -> int:
    """Players on the ice plus players in open lobbies; a host who is also in a game counts once."""
    playing = {name for game in games for side in game.sides for name in side}
    waiting = sum(max(0, lobby.players - (lobby.host in playing)) for lobby in lobbies)
    return len(playing) + waiting


# --- Rendering (pure: the same input always gives the same text) ----------------


def _plural(count: int, word: str, many: str | None = None) -> str:
    return f"**{count}** {word if count == 1 else many or word + 's'}"


def _every(seconds: int) -> str:
    if seconds == 60:
        return "every minute"
    if seconds % 60 == 0:
        return f"every {seconds // 60} minutes"
    return f"every {seconds} seconds"


def render_header(
    state: str,
    since: float | None,
    *,
    games: list[LiveGame] | None,
    lobbies: list[OpenLobby] | None,
    online: int | None,
    today: tuple[int, bool] | None,
    interval: int,
) -> str:
    """A None count means its source kept failing (or never answered), so it shows as "–"."""
    lines = [f"## {_HEADERS.get(state, _HEADERS[STATE_UNKNOWN])}"]
    if state == STATE_DOWN:
        lines.append(f"The server stopped answering <t:{int(since)}:R>." if since else "The server isn't answering.")
        lines.append(f"-# Still checking {_every(interval)}")
        return "\n".join(lines)
    lines.append(" · ".join((
        "**–** live games" if games is None else _plural(len(games), "live game"),
        "**–** lobbies" if lobbies is None else _plural(len(lobbies), "lobby", "lobbies"),
        f"**{'–' if online is None else online}** online",
    )))
    if today is None:
        lines.append("📅 **–** games played today")
    else:
        count, capped = today
        word = "game" if count == 1 and not capped else "games"
        lines.append(f"📅 **{count}{'+' if capped else ''}** {word} played today")
    return "\n".join(lines)


def render_live(
    games: list[LiveGame] | None, *, games_ok: bool = True, cap: int = LIST_CAP, interval: int = 60
) -> str:
    """Live games, one blank line apart. `games_ok` False: the source kept failing, so old rows are not shown."""
    lines = ["### 🏒 On the ice"]
    if not games_ok:
        lines.append("-# Live games come back as soon as the server answers.")
    elif games is None:
        lines.append("-# No data yet.")
    elif not games:
        soon = "within a minute" if interval <= 60 else "soon"
        lines.append(f"-# Nobody is playing. Open a lobby in the Overtime app and it shows up here {soon}.")
    else:
        rows = []
        for game in games[:cap]:
            players = " vs ".join(f"**{_side(side)}**" for side in game.sides) or "?"
            rows.append(f"{players}\n-# {game.mode} · started <t:{game.started}:R>")
        lines.append("\n\n".join(rows))
        if len(games) > cap:
            lines.append(f"-# +{len(games) - cap} more games")
    return "\n".join(lines)


def render_lobbies(lobbies: list[OpenLobby] | None, *, lobbies_ok: bool = True, cap: int = LIST_CAP) -> str | None:
    """Open lobbies, one line each, or None when there are none (the part is left out)."""
    if not lobbies_ok:
        return "### 🚪 Open lobbies\n-# Lobbies come back as soon as the server answers."
    if not lobbies:
        return None
    lines = ["### 🚪 Open lobbies"]
    for lobby in lobbies[:cap]:
        code = f"`{lobby.code}`" if lobby.code else ""
        lines.append(" · ".join(part for part in (f"**{_name(lobby.host)}**", lobby.mode, lobby.seats, code) if part))
    if len(lobbies) > cap:
        lines.append(f"-# +{len(lobbies) - cap} more lobbies")
    return "\n".join(lines)


def render_results(results: list[Result]) -> str | None:
    """Recent confirmed results, one line each, or None when there are none (the section is left out)."""
    if not results:
        return None
    lines = ["### ✅ Recent results"]
    for row in results:
        forfeit = " (forfeit)" if row.left else ""
        lines.append(f"**{_side(row.winners)}** {row.score} {_side(row.losers)}{forfeit}")
    return "\n".join(lines)


def _player_line(player: dict[str, Any]) -> str:
    rank = player.get("rank")
    ranked = isinstance(rank, int) and rank > 0
    marker = (_MEDALS.get(rank) or _KEYCAPS.get(rank) or f"`#{rank}`") if ranked else "▫️"
    rating = player.get("rating")
    parts = [marker]
    if isinstance(rating, (int, float)):
        parts.append(f"`{round(rating):>4}`")
    name = _name(player.get("name"))
    parts.append(f"**{name}**" if ranked and rank <= 3 else name)
    line = " ".join(parts)
    wins, losses = player.get("w"), player.get("l")
    if isinstance(wins, int) and isinstance(losses, int):
        line += f" · {wins}–{losses}"
    streak = player.get("streak")
    if isinstance(streak, int) and streak >= 3:
        line += f" · 🔥 {streak}"
    return line


def _highlight_line(highlight: dict[str, Any]) -> str:
    """'📈 Climber of the week — **Name** +99'. Some values already start with the player's name
    ('Name beat Other 2-0'); that name is bolded in place instead of being repeated."""
    icon = _HIGHLIGHT_ICONS.get(str(highlight.get("kind") or ""), "⭐")
    title = _name(highlight.get("title") or "Highlight")
    name, value = str(highlight.get("name") or "").strip(), str(highlight.get("value") or "").strip()
    if name and value.startswith(name):
        return f"{icon} {title} — **{_name(name)}**{_escape(value[len(name):])}"
    if name and name not in value:
        return f"{icon} {title} — **{_name(name)}** {_escape(value)}".rstrip()
    return f"{icon} {title} — {_escape(value)}"


def render_board(board: dict[str, Any] | None, *, stale_since: float | None = None) -> str:
    """The top BOARD_SIZE: emoji, rating, name, W–L and win streak.
    `stale_since`: the board kept failing; the last good one stays, marked with when it was fetched."""
    lines = ["### 🏆 Leaderboard"]
    if stale_since is not None:
        lines.append(f"-# *Not updated since <t:{int(stale_since)}:R>: the server isn't answering.*")
    if not isinstance(board, dict):
        lines.append("-# No data yet.")
        return "\n".join(lines)
    players = [p for p in board.get("players") or [] if isinstance(p, dict)][:BOARD_SIZE]
    if not players:
        lines.append("-# No rated games yet.")
    lines += [_player_line(player) for player in players]
    return "\n".join(lines)


def render_week(board: dict[str, Any] | None) -> str | None:
    """The week's highlights from the board, or None when there are none (the section is left out)."""
    if not isinstance(board, dict):
        return None
    rows = [_highlight_line(h) for h in board.get("highlights") or [] if isinstance(h, dict)][:LIST_CAP]
    return "\n".join(["### ⭐ This week", *rows]) if rows else None


# --- The message ---------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Panel:
    """What the message shows: sections split by dividers (each one or more text parts, spaced apart
    without a divider), an optional link button and a footer."""

    colour: int
    blocks: tuple[tuple[str, ...], ...]
    button_url: str | None
    footer: str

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
    if panel.button_url:
        container.add_item(
            discord.ui.ActionRow(
                discord.ui.Button(style=discord.ButtonStyle.link, label="Full leaderboard", url=panel.button_url)
            )
        )
    container.add_item(discord.ui.TextDisplay(panel.footer))
    view.add_item(container)
    return view


def dotted_name(name: str, state: str) -> str | None:
    """The channel name with its leading status dot swapped for `state`'s ('🔴・live' -> '🟢・live').
    A name without a dot gets one plus a '・'. None while the state is unknown."""
    dot = _DOTS.get(state)
    if dot is None:
        return None
    rest = _DOT_PREFIX.sub("", name, count=1)
    if rest == name:
        rest = f"・{name}"
    return dot + rest


# --- Saved state -------------------------------------------------------------


@dataclass(slots=True)
class PanelState:
    channel_id: int | None = None
    message_id: int | None = None
    status: str = STATE_UNKNOWN
    since: float | None = None
    # The message format of `message_id`; 0 is the embed panel from before LAYOUT_VERSION 2.
    layout: int = 0


class PanelStore:
    def __init__(self, path: Path) -> None:
        self.path = path

    def load(self) -> PanelState:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return PanelState()
        except (OSError, ValueError):
            LOGGER.warning("Could not read %s; starting the Overtime panel fresh", self.path)
            return PanelState()
        if not isinstance(raw, dict):
            return PanelState()

        def _int(value: Any) -> int | None:
            return value if isinstance(value, int) else None

        since = raw.get("since")
        return PanelState(
            channel_id=_int(raw.get("channel_id")),
            message_id=_int(raw.get("message_id")),
            status=raw.get("status") if raw.get("status") in _STATE_LABELS else STATE_UNKNOWN,
            since=float(since) if isinstance(since, (int, float)) else None,
            layout=_int(raw.get("layout")) or 0,
        )

    async def save(self, state: PanelState) -> None:
        try:
            await asyncio.to_thread(atomic_write_json, self.path, asdict(state))
        except OSError:
            LOGGER.warning("Could not save the Overtime panel state %s", self.path)


# --- The cog -------------------------------------------------------------------


def _describe(exc: BaseException) -> str:
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP {exc.response.status_code}"
    return type(exc).__name__


# Cut-down versions tried in order until the text fits TEXT_BUDGET: (list cap, results, highlights).
_FALLBACKS = ((LIST_CAP, RESULTS_SHOWN, True), (3, 2, True), (2, 1, False), (1, 0, False))


class LiveStatusCog(commands.Cog):
    def __init__(
        self,
        bot: HelperBot,
        *,
        client: OvertimeClient | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        config = bot.config
        if config.status_channel_id is None or not config.overtime_url:
            raise ValueError("LiveStatusCog needs status_channel_id and overtime_url")
        self.bot = bot
        self.channel_id: int = config.status_channel_id
        self.panels = config.status_panels
        self.extras = config.status_extras
        self.interval = config.status_interval_seconds
        self.board_url = f"{config.overtime_url}/board"
        # "Games played today" counts from midnight in this zone.
        self.zone = ZoneInfo(config.status_timezone)
        self.client = client or OvertimeClient(config.overtime_url)
        self.store = PanelStore(config.data_dir / "helper" / "live_status.json")
        self.state = self.store.load()
        if self.state.channel_id != self.channel_id:
            self.state = PanelState(channel_id=self.channel_id)
        self._clock = clock
        self._lock = asyncio.Lock()
        self._board: dict[str, Any] | None = None
        self._games: list[LiveGame] | None = None
        self._lobbies: list[OpenLobby] | None = None
        self._results: list[Result] = []
        self._today: tuple[int, bool] | None = None
        self._started: dict[int, int] = {}
        self._opened: dict[str, int] = {}
        self._bad_ticks = 0
        # Failed fetches in a row and the last success, per source: a source that keeps failing
        # is shown as unavailable instead of leaving old games or lobbies up as if they were live.
        self._fails = dict.fromkeys(_SOURCES, 0)
        self._ok_at: dict[str, float] = {}
        self._last_key: Panel | None = None
        self._last_edit = 0.0
        self._slow_until = 0.0
        self._last_error: str | None = None
        self._discord_error: str | None = None
        self._presence: str | None = None
        self._rename_task: asyncio.Task[None] | None = None
        self._last_rename = 0.0
        self.dot_off: str | None = None
        self.disabled: str | None = None
        self._update_loop.change_interval(seconds=self.interval)

    async def cog_load(self) -> None:
        self._update_loop.start()

    async def cog_unload(self) -> None:
        self._update_loop.cancel()
        if self._rename_task is not None:
            self._rename_task.cancel()
        await self.client.aclose()

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        # A fresh gateway session starts without the presence; send it again on the next check.
        self._presence = None

    @tasks.loop(seconds=60)
    async def _update_loop(self) -> None:
        try:
            await self.tick()
        except Exception:  # noqa: BLE001 - an escaping exception stops the loop for good
            LOGGER.exception("Overtime panel update failed")

    @_update_loop.before_loop
    async def _before_update_loop(self) -> None:
        await self.bot.wait_until_ready()

    # --- One update ------------------------------------------------------

    async def tick(self, *, force: bool = False) -> None:
        async with self._lock:
            if self.disabled:
                return
            channel = self._channel()
            if channel is None:
                return
            now = self._clock()
            await self._fetch(now)
            key = self.render(checked_at=None)
            refresh = SLOW_REFRESH_SECONDS if now < self._slow_until else REFRESH_SECONDS
            due = (
                force
                or self.state.message_id is None
                or self.state.layout != LAYOUT_VERSION
                or key != self._last_key
                or now - self._last_edit >= refresh - _REFRESH_SLACK
            )
            if due and await self._publish(channel, self.render(checked_at=now), now):
                self._last_key, self._last_edit = key, now
            await self._update_presence()
            self._maybe_rename(channel, now)

    def _fresh(self, source: str) -> bool:
        return self._fails[source] < DOWN_AFTER_FAILURES

    def render(self, *, checked_at: float | None) -> Panel:
        """The panel, cut down step by step if its text would pass Discord's limit."""
        panel = self._render(checked_at, *_FALLBACKS[0])
        for caps in _FALLBACKS[1:]:
            if panel.text_length() <= TEXT_BUDGET:
                break
            panel = self._render(checked_at, *caps)
        if panel.text_length() > TEXT_BUDGET:  # only with absurd names or rules; never let Discord refuse it
            parts = sum(len(block) for block in panel.blocks)
            share = max(200, (TEXT_BUDGET - len(panel.footer)) // max(1, parts))
            blocks = tuple(
                tuple(p if len(p) <= share else p[: share - 1] + "…" for p in block) for block in panel.blocks
            )
            panel = Panel(panel.colour, blocks, panel.button_url, panel.footer)
        return panel

    def _render(self, checked_at: float | None, cap: int, results: int, highlights: bool) -> Panel:
        games_ok, lobbies_ok, board_ok = self._fresh("history"), self._fresh("lobbies"), self._fresh("board")
        games = self._games if games_ok else None
        lobbies = self._lobbies if lobbies_ok else None
        blocks: list[tuple[str, ...]] = []
        for name in self.panels:
            if name == "status":
                online = online_count(games, lobbies) if games is not None and lobbies is not None else None
                header = render_header(
                    self.state.status,
                    self.state.since,
                    games=games,
                    lobbies=lobbies,
                    online=online,
                    today=self._today if games_ok else None,
                    interval=self.interval,
                )
                blocks.append((header,))
            elif name == "live":
                live = render_live(self._games, games_ok=games_ok, cap=cap, interval=self.interval)
                waiting = render_lobbies(self._lobbies, lobbies_ok=lobbies_ok, cap=cap)
                blocks.append((live, waiting) if waiting else (live,))
            elif name == "results" and results:
                text = render_results(self._results[:results])
                if text:
                    blocks.append((text,))
            elif name == "board":
                stale_since = None if board_ok else self._ok_at.get("board")
                blocks.append((render_board(self._board, stale_since=stale_since),))
                week = render_week(self._board) if highlights else None
                if week:
                    blocks.append((week,))
        footer = f"Updated <t:{int(checked_at)}:R>" if checked_at is not None else f"Updates {_every(self.interval)}"
        return Panel(
            _COLOURS.get(self.state.status, _COLOURS[STATE_UNKNOWN]),
            tuple(blocks),
            self.board_url if "board" in self.panels else None,
            f"-# {footer}",
        )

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

    def _disable(self, reason: str) -> None:
        self.disabled = reason
        LOGGER.warning("Overtime panel off: %s", reason)

    async def _fetch(self, now: float) -> None:
        results = await asyncio.gather(
            self.client.board(), self.client.lobbies(), self.client.history(), return_exceptions=True
        )
        errors = []
        for name, result in zip(_SOURCES, results):
            if isinstance(result, BaseException) and not isinstance(result, Exception):
                raise result
            if isinstance(result, Exception):
                self._fails[name] += 1
                errors.append(f"{name}: {_describe(result)}")
                continue
            self._fails[name] = 0
            self._ok_at[name] = now
            if name == "board":
                self._board = result
            elif name == "lobbies":
                self._lobbies = open_lobbies(result, self._opened, now)
            else:
                self._games = live_games(result, self._started, now)
                self._results = recent_results(result)
                self._today = games_today(result, now, self.zone)

        if not errors:
            self._bad_ticks = 0
            status = STATE_UP
        else:
            self._bad_ticks += 1
            self._last_error = "; ".join(errors)
            if self._bad_ticks == 1:
                LOGGER.warning("Overtime API check failed (%s)", self._last_error)
            if self._bad_ticks < DOWN_AFTER_FAILURES:
                status = self.state.status
            else:
                status = STATE_DOWN if len(errors) == len(results) else STATE_PARTIAL
        if status != self.state.status:
            LOGGER.info("Overtime API: %s -> %s", self.state.status, status)
            self.state.status, self.state.since = status, now
            await self.store.save(self.state)

    async def _publish(self, channel: Any, panel: Panel, now: float) -> bool:
        view = build_view(panel)
        current = self.state.message_id if self.state.layout == LAYOUT_VERSION else None
        if current is not None:
            try:
                await asyncio.wait_for(channel.get_partial_message(current).edit(view=view), EDIT_TIMEOUT_SECONDS)
                self._discord_error = None
                return True
            except TimeoutError:
                LOGGER.warning("Editing the Overtime panel took over %.0f s (rate limited); posting it again",
                               EDIT_TIMEOUT_SECONDS)
                self._slow_until = now + SLOW_FOR_SECONDS
            except discord.NotFound:
                LOGGER.info("Overtime panel message %s is gone; posting a new one", current)
                self.state.message_id = None
            except discord.Forbidden as exc:
                self._disable(f"no permission to edit in channel {self.channel_id} ({exc.text or exc.status})")
                return False
            except discord.HTTPException as exc:
                if exc.code != OLD_MESSAGE_EDIT_LIMIT:
                    self._discord_error = f"edit failed: HTTP {exc.status}"
                    LOGGER.warning("Could not edit the Overtime panel: %s", exc)
                    return False
                LOGGER.warning("Discord limits edits to the old Overtime panel; posting it again")
                self._slow_until = now + SLOW_FOR_SECONDS
        # A new post: the first one, a deleted message, an older format or Discord's edit limit.
        old = self.state.message_id
        try:
            message = await channel.send(view=view)
        except discord.Forbidden as exc:
            self._disable(f"no permission to post in channel {self.channel_id} ({exc.text or exc.status})")
            return False
        except discord.HTTPException as exc:
            self._discord_error = f"post failed: HTTP {exc.status}"
            LOGGER.warning("Could not post the Overtime panel: %s", exc)
            return False
        self._discord_error = None
        self.state.message_id, self.state.layout = message.id, LAYOUT_VERSION
        await self.store.save(self.state)
        if old is not None and old != message.id:
            try:  # deleted only after the new post worked, so the channel is never left empty
                await channel.get_partial_message(old).delete()
            except discord.NotFound:
                pass
            except discord.HTTPException as exc:
                LOGGER.warning("Could not delete the old Overtime panel %s: %s", old, exc)
        return True

    # --- Extras: presence and the channel's status dot ------------------------

    def presence_text(self) -> str | None:
        """'1 game · 1 lobby', shown as 'Watching …'. None while the state is unknown."""
        if self.state.status == STATE_UNKNOWN:
            return None
        if self.state.status == STATE_DOWN:
            return "Overtime · server down"
        games = len(self._games or []) if self._fresh("history") else 0
        lobbies = len(self._lobbies or []) if self._fresh("lobbies") else 0
        parts = []
        if games:
            parts.append(f"{games} game{'s' if games != 1 else ''}")
        if lobbies:
            parts.append(f"{lobbies} {'lobby' if lobbies == 1 else 'lobbies'}")
        if parts:
            return " · ".join(parts)
        ranked = self._board.get("ranked") if isinstance(self._board, dict) else None
        return f"the rink · {ranked} ranked" if isinstance(ranked, int) else "the rink"

    async def _update_presence(self) -> None:
        if "presence" not in self.extras:
            return
        text = self.presence_text()
        if text is None or text == self._presence:
            return
        try:
            await self.bot.change_presence(activity=discord.Activity(type=discord.ActivityType.watching, name=text))
        except Exception as exc:  # noqa: BLE001 - a presence failure must not stop the panel
            LOGGER.warning("Could not set the bot's presence: %s", exc)
            return
        self._presence = text

    def _maybe_rename(self, channel: Any, now: float) -> None:
        """Start a channel rename when the dot is wrong. It runs as its own task: discord.py waits
        out the rename rate limit instead of failing, which must never hold up the panel."""
        if "channel_dot" not in self.extras or self.dot_off:
            return
        if self._rename_task is not None and not self._rename_task.done():
            return
        name = getattr(channel, "name", None)
        wanted = dotted_name(name, self.state.status) if isinstance(name, str) else None
        if wanted is None or wanted == name or now - self._last_rename < RENAME_GAP_SECONDS:
            return
        self._last_rename = now
        self._rename_task = asyncio.create_task(self._rename(channel, wanted))

    async def _rename(self, channel: Any, name: str) -> None:
        try:
            await channel.edit(name=name, reason="Overtime server status")
        except discord.Forbidden:
            self.dot_off = "the bot needs Manage Channels on the panel channel"
            LOGGER.warning("Overtime channel dot off: %s", self.dot_off)
        except discord.HTTPException as exc:
            LOGGER.warning("Could not rename the Overtime channel: %s", exc)

    # --- Commands and status -----------------------------------------------

    def status_line(self) -> str:
        if self.disabled:
            return f"off: {self.disabled}"
        parts = [f"<#{self.channel_id}>", _STATE_LABELS.get(self.state.status, self.state.status)]
        if self._last_edit:
            parts.append(f"updated <t:{int(self._last_edit)}:R>")
        if self._bad_ticks and self._last_error:
            parts.append(f"failing: {self._last_error}")
        if self._discord_error:
            parts.append(f"Discord {self._discord_error}")
        if self._clock() < self._slow_until:
            parts.append(f"refreshing every {SLOW_REFRESH_SECONDS // 60} minutes after Discord's edit limit")
        if self.dot_off:
            parts.append(f"channel dot off: {self.dot_off}")
        return ", ".join(parts)

    @app_commands.command(
        name="status_panel_repost", description="Post the Overtime panel again and refresh it now (owner only)."
    )
    @app_commands.guild_only()
    async def status_panel_repost(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.bot.config.owner_id:
            await interaction.response.send_message(f"Only {self.bot.owner_name} can use this.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with self._lock:
            self.disabled = None  # retry after the owner fixed permissions or the channel
            self.dot_off = None
            self._last_rename = 0.0
            channel = self._channel()
            if channel is not None and self.state.message_id is not None:
                try:
                    await channel.get_partial_message(self.state.message_id).delete()
                except discord.NotFound:
                    pass
                except discord.HTTPException as exc:
                    LOGGER.warning("Could not delete the old Overtime panel: %s", exc)
            self.state.message_id = None
        await self.tick(force=True)
        if self.disabled or self.state.message_id is None:
            text = f"Couldn't post the panel: {self.disabled or self._last_error or 'see the bot logs'}."
        else:
            text = f"Posted in <#{self.channel_id}>."
        await interaction.followup.send(text, ephemeral=True)
