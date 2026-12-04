from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import discord
import httpx

from market_digest_bot.config import ConfigError
from market_digest_bot.helper.config import (
    DEFAULT_STATUS_EXTRAS,
    STATUS_PANELS,
    parse_status_settings,
    parse_status_timezone,
)
from market_digest_bot.helper.live_status import (
    ServerTotals,
    online_now,
    render_stats,
    server_totals,
    BOARD_SIZE,
    LAYOUT_VERSION,
    LIST_CAP,
    OLD_MESSAGE_EDIT_LIMIT,
    RENAME_GAP_SECONDS,
    RESULTS_SHOWN,
    STATE_DOWN,
    STATE_PARTIAL,
    STATE_UNKNOWN,
    STATE_UP,
    TEXT_BUDGET,
    WEEK_SECONDS,
    LiveStatusCog,
    OvertimeClient,
    PanelState,
    PanelStore,
    build_view,
    dotted_name,
    games_played,
    live_games,
    local_midnight,
    match_sides,
    mode_label,
    open_lobbies,
    recent_results,
    render_board,
    render_header,
    render_live,
    render_lobbies,
    render_results,
    render_week,
    short_rules,
)
from helper_fakes import CHANNEL_ID, GUILD_ID, NOW, Clock, FakeChannel
from helper_fakes import container_of as _container
from helper_fakes import http_error as _http_error
from helper_fakes import view_text as _text

OWNER_ID = 333


def _board(players: int = 12) -> dict[str, Any]:
    return {
        "players": [
            {"rank": i, "name": f"Player{i}", "rating": 1200 - i * 30, "tier": "Pro" if i <= 2 else "Rookie",
             "w": 10 - i % 5, "l": i % 3, "streak": 4 if i == 1 else -1, "placing": 0}
            for i in range(1, players + 1)
        ],
        "ranked": players,
        "highlights": [{"kind": "climber", "title": "Climber of the week", "pid": "a1", "name": "Player1", "value": "+99"}],
        "recent": [],
        "tiers": [],
        "placement": 5,
        "updated": NOW,
    }


def _lobby(code: str = "AB12C", age: int = 30, host: str = "Host") -> dict[str, Any]:
    return {"code": code, "host": host, "players": 1, "age": age, "mode": "versus", "kind": "quick", "cap": 2,
            "split": False}


def _match(match_id: int = 7, live: int = 120, players: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {
        "id": match_id, "started": NOW - 300, "code": "WS8V9", "rules": "4 min · Competitive", "mode": "versus",
        "claims": {}, "players": players or [{"pid": "a", "name": "Alpha"}, {"pid": "b", "name": "Bravo"}],
        "forfeit": None, "result": {"status": "open"}, "deltas": None, "live": live,
    }


def _finished(match_id: int = 5, at: float = NOW - 600, winner: str = "b", mode: str = "versus") -> dict[str, Any]:
    """A confirmed pair match like the real history: Bravo (OTT) beat Alpha (CAR) 4-0."""
    return {
        "id": match_id, "started": at - 900, "code": None, "rules": "Default rules", "mode": mode,
        "claims": {"a": {"team": "CAR", "for": 0, "against": 4, "at": at},
                   "b": {"team": "OTT", "for": 4, "against": 0, "at": at - 2}},
        "players": [{"pid": "a", "name": "Alpha"}, {"pid": "b", "name": "Bravo"}],
        "forfeit": None,
        "result": {"status": "confirmed", "teams": {"a": "CAR", "b": "OTT"},
                   "scores": {"a": 0 if winner == "b" else 4, "b": 4 if winner == "b" else 0}, "winner": winner,
                   "waiting_for": None, "left": None, "forfeit": False},
        "deltas": {"a": -13, "b": 22} if winner == "b" else {"a": 22, "b": -13},
    }


def _team_finished() -> dict[str, Any]:
    players = [{"pid": p, "name": p.upper(), "side": 0 if p in "ab" else 1} for p in "abcd"]
    return {
        "id": 9, "started": NOW - 2000, "mode": "versus", "claims": {}, "players": players, "forfeit": None,
        "result": {"status": "confirmed", "teams": {"a": "TOR", "b": "TOR", "c": "MTL", "d": "MTL"},
                   "scores": {"a": 3, "b": 3, "c": 2, "d": 2}, "winner": "c", "winners": ["c", "d"],
                   "sides": [{"side": 0, "pids": ["a", "b"], "score": 2, "won": False},
                             {"side": 1, "pids": ["c", "d"], "score": 3, "won": True}]},
        "deltas": {"a": -10, "b": -12, "c": 11, "d": 11},
    }


class FakeClient:
    def __init__(self) -> None:
        self.board_data: Any = _board()
        self.lobby_data: Any = [_lobby()]
        self.history_data: Any = [_match(), _finished()]
        self.standings: Any = None
        self.closed = False

    async def board(self) -> dict[str, Any]:
        return self._give(self.board_data)

    async def lobbies(self) -> list[dict[str, Any]]:
        return self._give(self.lobby_data)

    async def history(self) -> list[dict[str, Any]]:
        return self._give(self.history_data)

    @staticmethod
    def _give(value: Any) -> Any:
        if isinstance(value, Exception):
            raise value
        return value

    def fail_all(self) -> None:
        self.board_data = self.lobby_data = self.history_data = httpx.ConnectError("down")

    async def aclose(self) -> None:
        self.closed = True


def _bot(
    data_dir: Path,
    channel: FakeChannel | None,
    panels: tuple[str, ...] = STATUS_PANELS,
    extras: tuple[str, ...] = DEFAULT_STATUS_EXTRAS,
    interval: int = 60,
) -> SimpleNamespace:
    config = SimpleNamespace(
        status_channel_id=CHANNEL_ID, overtime_url="https://example.com", status_interval_seconds=interval,
        status_panels=panels, status_extras=extras, data_dir=data_dir, guild_ids=frozenset({GUILD_ID}),
        owner_id=OWNER_ID, status_timezone="Europe/Bratislava",
    )

    async def wait_until_ready() -> None:
        return None

    return SimpleNamespace(
        config=config,
        owner_name="Owner",
        get_channel=lambda channel_id: channel if channel is not None and channel_id == channel.id else None,
        wait_until_ready=wait_until_ready,
        change_presence=AsyncMock(),
    )


class RenderTests(unittest.TestCase):
    def test_board_rows_have_medals_ratings_and_streaks_without_tiers(self) -> None:
        text = render_board(_board(15))
        lines = text.splitlines()
        self.assertEqual(lines[0], "### 🏆 Leaderboard")
        self.assertEqual(lines[1], "🥇 `1170` **Player1** · 9–1 · 🔥 4")
        self.assertIn("🥈", lines[2])
        self.assertIn("🥉 `1110` **Player3**", lines[3])
        self.assertIn("4️⃣ `1080` Player4 · ", text)  # no bold below the top 3
        self.assertIn("🔟", text)
        self.assertNotIn("Player11", text)
        self.assertEqual(len(lines), 1 + BOARD_SIZE)
        for gone in ("Pro", "Rookie", "This week", "Climber"):
            self.assertNotIn(gone, text)

    def test_ratings_line_up(self) -> None:
        board = _board(1)
        board["players"][0]["rating"] = 988
        self.assertIn("` 988`", render_board(board))

    def test_board_empty_states(self) -> None:
        self.assertIn("No data yet.", render_board(None))
        self.assertIn("No rated games yet.", render_board(_board(0)))

    def test_board_marks_placement_players_without_a_label(self) -> None:
        board = _board(1)
        board["players"].append({"rank": None, "name": "Newbie", "rating": 1000, "tier": None, "w": 1, "l": 0})
        text = render_board(board)
        self.assertEqual(text.splitlines()[-1], "▫️ `1000` Newbie · 1–0")
        self.assertNotIn("Placement", text)

    def test_stale_board_is_kept_and_marked(self) -> None:
        text = render_board(_board(2), stale_since=NOW)
        self.assertIn("Player1", text)
        self.assertIn(f"Not updated since <t:{int(NOW)}:R>", text)

    def test_week_highlights_have_icons_and_bold_names(self) -> None:
        self.assertEqual(render_week(_board()), "### ⭐ This week\n📈 Climber of the week — **Player1** +99")
        board = _board(1)
        board["highlights"] = [
            {"kind": "upset", "title": "Upset of the week", "name": "Zed_Example",
             "value": "Zed_Example beat Player1 2-0 (27% chance)"},
            {"kind": "active", "title": "Most active", "name": "Player1", "value": "12 games this week"},
            {"kind": "streak", "title": "Hot streak", "name": "Player2", "value": "6 wins in a row"},
            {"kind": "new", "title": "Something new", "name": "", "value": "Player3 did it"},
        ]
        text = render_week(board)
        self.assertIn("💥 Upset of the week — **Zed\\_Example** beat Player1 2\\-0 \\(27% chance\\)", text)
        self.assertEqual(text.count("Zed"), 1)  # a name the value starts with is bolded, not repeated
        self.assertIn("🏃 Most active — **Player1** 12 games this week", text)
        self.assertIn("🔥 Hot streak — **Player2** 6 wins in a row", text)
        self.assertIn("⭐ Something new — Player3 did it", text)

    def test_week_is_left_out_without_highlights(self) -> None:
        board = _board(1)
        board["highlights"] = []
        self.assertIsNone(render_week(board))
        self.assertIsNone(render_week(None))

    def test_live_caps_long_lists(self) -> None:
        games = live_games([_match(i) for i in range(1, LIST_CAP + 4)], {}, NOW)
        text = render_live(games)
        self.assertIn("-# +3 more games", text)
        self.assertEqual(text.count(" vs "), LIST_CAP)

    def test_live_rows_show_mode_and_start_a_blank_line_apart(self) -> None:
        games = live_games([_match(1), _match(2, live=60)], {}, NOW)
        start1, start2 = int(NOW - 120), int(NOW - 60)
        self.assertEqual(
            render_live(games),
            "### 🏒 On the ice\n"
            f"**Alpha** vs **Bravo**\n-# Versus · started <t:{start1}:R>\n\n"
            f"**Alpha** vs **Bravo**\n-# Versus · started <t:{start2}:R>",
        )

    def test_live_empty_and_unreachable(self) -> None:
        self.assertIn("Nobody is playing.", render_live([]))
        self.assertIn("No data yet.", render_live(None))
        self.assertIn("Live games come back as soon as the server answers.", render_live([], games_ok=False))
        self.assertIn("shows up here soon", render_live([], interval=120))

    def test_lobbies_are_one_line_each(self) -> None:
        lobbies = open_lobbies([_lobby(), _lobby("XY", age=10, host="Other")], {}, NOW)
        self.assertEqual(
            render_lobbies(lobbies),
            "### 🚪 Open lobbies\n**Host** · Versus · 1/2 · `AB12C`\n**Other** · Versus · 1/2 · `XY`",
        )
        many = open_lobbies([_lobby(f"C{i}") for i in range(LIST_CAP + 2)], {}, NOW)
        self.assertIn("-# +2 more lobbies", render_lobbies(many))

    def test_lobbies_empty_and_unreachable(self) -> None:
        self.assertIsNone(render_lobbies([]))
        self.assertIsNone(render_lobbies(None))
        self.assertIn("Lobbies come back as soon as the server answers.", render_lobbies([], lobbies_ok=False))

    def test_live_start_time_is_stable_across_ticks(self) -> None:
        started: dict[int, int] = {}
        first = live_games([_match(live=120)], started, NOW)
        later = live_games([_match(live=181), _finished()], started, NOW + 60.4)
        self.assertEqual(first, later)
        live_games([], started, NOW + 120)
        self.assertEqual(started, {})

    def test_lobby_opening_time_is_stable_and_forgotten_when_closed(self) -> None:
        opened: dict[str, int] = {}
        first = open_lobbies([_lobby(age=30)], opened, NOW)
        later = open_lobbies([_lobby(age=91)], opened, NOW + 60.7)
        self.assertEqual(first[0].opened, later[0].opened)
        self.assertEqual(first[0].seats, "1/2")
        open_lobbies([], opened, NOW)
        self.assertEqual(opened, {})

    def test_team_match_groups_players_by_side(self) -> None:
        players = [
            {"pid": "a", "name": "A", "side": 0}, {"pid": "b", "name": "B", "side": 0},
            {"pid": "c", "name": "C", "side": 1}, {"pid": "d", "name": "D", "side": 1, "left": True},
        ]
        self.assertEqual(match_sides({"players": players}), (("A", "B"), ("C",)))
        self.assertEqual(match_sides(_match()), (("Alpha",), ("Bravo",)))
        game = live_games([{**_match(), "players": players}], {}, NOW)[0]
        self.assertEqual(game.mode, "Versus 2v1")
        self.assertIn("**A & B** vs **C**", render_live([game]))

    def test_big_sides_show_three_names_and_a_count(self) -> None:
        players = [{"pid": f"{s}{i}", "name": f"{s}{i}", "side": n} for n, s in enumerate("PQ") for i in range(6)]
        game = live_games([{**_match(), "mode": "chel_club", "players": players}], {}, NOW)[0]
        text = render_live([game])
        self.assertIn("**P0 & P1 & P2 +3** vs **Q0 & Q1 & Q2 +3**\n-# Chel Club 6v6 · started", text)

    def test_names_are_escaped_and_capped(self) -> None:
        games = live_games([_match(players=[{"name": "*x*"}, {"name": "N" * 40}])], {}, NOW)
        self.assertIn("**\\*x\\*** vs **" + "N" * 23 + "…**", render_live(games))

    def test_rows_with_missing_keys_still_render(self) -> None:
        self.assertIn("?", render_live(live_games([{"id": 1, "live": 5}], {}, NOW)))
        self.assertIn("**?** · Versus · ?", render_lobbies(open_lobbies([{}], {}, NOW)))

    def test_mode_labels_and_short_rules(self) -> None:
        self.assertEqual(mode_label("threes"), "3-on-3")
        self.assertEqual(mode_label("threes", (("a", "b", "c"), ("d", "e", "f"))), "3-on-3")
        self.assertEqual(mode_label("chel_ones"), "Chel Ones")
        self.assertEqual(mode_label("chel_proam"), "Chel Pro-Am")
        self.assertEqual(mode_label("chel_dropin3", (("a", "b", "c"), ("d", "e", "f"))), "Chel Drop-in 3v3")
        self.assertEqual(mode_label("some_new_mode"), "Some new mode")
        self.assertEqual(mode_label(None), "Versus")
        self.assertEqual(short_rules("5 min · Full sim · Penalties off · 5 min 3 on 3, then shootout"), "5 min · Full sim")
        self.assertEqual(short_rules("Default rules"), "")

    def test_header_shows_games_played_today_and_this_week(self) -> None:
        up = render_header(STATE_UP, NOW, today=(12, False), week=(106, False), interval=60)
        self.assertEqual(up, "## 🟢 Overtime is online\n📅 **12** games played today · **106** this week")
        one = render_header(STATE_UP, NOW, today=(1, False), week=(1, False), interval=60)
        self.assertIn("📅 **1** game played today · **1** this week", one)
        busy = render_header(STATE_UP, NOW, today=(200, True), week=(200, True), interval=60)
        self.assertIn("📅 **200+** games played today · **200+** this week", busy)

    def test_header_states(self) -> None:
        unknown = render_header(STATE_UNKNOWN, None, today=None, week=None, interval=60)
        self.assertEqual(unknown, "## ⚪ Checking Overtime…\n📅 **–** games played today · **–** this week")
        down = render_header(STATE_DOWN, NOW, today=None, week=None, interval=30)
        self.assertEqual(
            down,
            f"## 🔴 Overtime is unreachable\nThe server stopped answering <t:{int(NOW)}:R>.\n"
            "-# Still checking every 30 seconds",
        )
        partial = render_header(STATE_PARTIAL, NOW, today=(3, False), week=(20, False), interval=60)
        self.assertEqual(partial, "## 🟠 Overtime is partly answering\n📅 **3** games played today · **20** this week")

    def test_games_played_since_local_midnight(self) -> None:
        zone = ZoneInfo("Europe/Bratislava")
        midnight = datetime(2027, 1, 15, tzinfo=zone).timestamp()  # NOW is 09:00 there, 08:00 UTC
        self.assertEqual(local_midnight(NOW, zone), midnight)

        def game(started: float, status: str = "confirmed", **extra: Any) -> dict[str, Any]:
            return {"id": 1, "started": started, "result": {"status": status}, **extra}

        matches = [
            game(midnight), game(midnight + 60, "disputed"), game(midnight + 120, "waiting"),
            game(midnight + 180, "open"),  # abandoned or still unreported
            game(midnight + 240, "waiting", live=30),  # still on the ice
            game(midnight - 1), {"id": 2, "result": {"status": "confirmed"}},
        ]
        self.assertEqual(games_played(matches, midnight), (3, False))
        self.assertEqual(games_played(matches, NOW - WEEK_SECONDS), (4, False))

    def test_local_midnight_uses_summer_time(self) -> None:
        zone = ZoneInfo("Europe/Bratislava")
        now = datetime(2027, 7, 15, 0, 30, tzinfo=zone).timestamp()  # 22:30 UTC the day before
        late = {"started": datetime(2027, 7, 14, 23, 50, tzinfo=zone).timestamp(), "result": {"status": "confirmed"}}
        early = {"started": datetime(2027, 7, 15, 0, 10, tzinfo=zone).timestamp(), "result": {"status": "confirmed"}}
        self.assertEqual(games_played([late, early], local_midnight(now, zone)), (1, False))

    def test_games_played_is_capped_only_when_the_whole_page_is_in_range(self) -> None:
        recent = {"started": NOW - 60, "result": {"status": "confirmed"}}
        old = {"started": NOW - 8 * 86_400, "result": {"status": "confirmed"}}
        week = NOW - WEEK_SECONDS
        self.assertEqual(games_played([recent] * 3, week, limit=3), (3, True))
        self.assertEqual(games_played([recent, recent, old], week, limit=3), (2, False))
        self.assertEqual(games_played([recent] * 2, week, limit=3), (2, False))

    def test_pair_result(self) -> None:
        (row,) = recent_results([_match(), _finished()])
        self.assertEqual((row.winners, row.losers, row.score), (("Bravo",), ("Alpha",), "4–0"))
        self.assertEqual((row.teams, row.deltas, row.finished), ("OTT vs CAR", "+22 / −13", int(NOW - 600)))
        self.assertEqual(
            render_results([row]), f"### ✅ Recent results\n**Bravo** 4–0 Alpha · <t:{int(NOW - 600)}:R>"
        )

    def test_team_result_and_forfeit(self) -> None:
        forfeit = _finished(6, at=NOW - 100)
        forfeit["claims"] = {}
        forfeit["result"].update(left="a", forfeit=True, scores={"a": 0, "b": 1})
        team, quit_ = recent_results([_team_finished(), forfeit])[::-1]
        self.assertEqual((team.winners, team.losers, team.score), (("C", "D"), ("A", "B"), "3–2"))
        self.assertEqual((team.mode, team.teams, team.deltas), ("Versus 2v2", "MTL vs TOR", ""))  # deltas differ
        self.assertIn("\n**C & D** 3–2 A & B · <t:", render_results([team]))
        self.assertEqual(quit_.finished, int(NOW - 100 - 900))  # no claims: the start time
        self.assertEqual(
            render_results([quit_]), f"### ✅ Recent results\n**Bravo** 1–0 Alpha (forfeit) · <t:{quit_.finished}:R>"
        )

    def test_result_without_a_time_has_no_timestamp(self) -> None:
        (row,) = recent_results([{**_finished(), "claims": {}, "started": None}])
        self.assertEqual(row.finished, 0)
        self.assertEqual(render_results([row]), "### ✅ Recent results\n**Bravo** 4–0 Alpha")

    def test_only_confirmed_two_sided_results_newest_first(self) -> None:
        disputed = {**_finished(1), "result": {"status": "disputed"}}
        ones = {**_finished(2), "result": {"status": "confirmed", "sides": [{"score": 1, "won": True}]}}
        no_score = _finished(3)
        no_score["result"] = {**no_score["result"], "scores": {"a": None, "b": None}}
        valid = [_finished(10 + i, at=NOW - 10 * (i + 1)) for i in range(RESULTS_SHOWN + 1)]
        rows = recent_results([disputed, ones, no_score, *valid[::-1]])
        self.assertEqual([r.finished for r in rows], [int(NOW - 10 * (i + 1)) for i in range(RESULTS_SHOWN)])
        self.assertEqual(RESULTS_SHOWN, 6)
        self.assertIsNone(render_results([]))

    def test_channel_dot(self) -> None:
        self.assertEqual(dotted_name("🔴・overtime-live", STATE_UP), "🟢・overtime-live")
        self.assertEqual(dotted_name("🟢・overtime-live", STATE_DOWN), "🔴・overtime-live")
        self.assertEqual(dotted_name("overtime-live", STATE_PARTIAL), "🟠・overtime-live")
        self.assertIsNone(dotted_name("🔴・overtime-live", STATE_UNKNOWN))


class ClientTests(unittest.TestCase):
    def test_parses_routes_and_returns_the_whole_history(self) -> None:
        seen: list[tuple[str, str, bytes]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append((request.method, request.url.path, request.content))
            if request.url.path == "/api/board":
                return httpx.Response(200, json=_board(2))
            if request.url.path == "/api/lobbies/all":
                return httpx.Response(200, json={"lobbies": [_lobby()]})
            return httpx.Response(200, json={"matches": [_match(1), _finished(2), "junk"], "me": None,
                                             "players": [{"pid": "a", "played": 1, "gf": 0}, "junk"]})

        standings: list[Any] = []

        async def run() -> tuple[Any, Any, Any]:
            client = OvertimeClient("https://example.com", transport=httpx.MockTransport(handler))
            self_standings = client.standings
            try:
                result = await client.board(), await client.lobbies(), await client.history()
                standings.extend([self_standings, client.standings])
                return result
            finally:
                await client.aclose()

        board, lobbies, history = asyncio.run(run())
        self.assertEqual(board["ranked"], 2)
        self.assertEqual(lobbies[0]["code"], "AB12C")
        self.assertEqual([m["id"] for m in history], [1, 2])
        self.assertEqual(standings, [None, [{"pid": "a", "played": 1, "gf": 0}]])
        self.assertEqual(seen[2][:2], ("POST", "/api/history"))
        self.assertEqual(json.loads(seen[2][2]), {"limit": 200, "teams": True})

    def test_server_error_raises(self) -> None:
        async def run() -> None:
            client = OvertimeClient("https://example.com", transport=httpx.MockTransport(lambda r: httpx.Response(502)))
            try:
                await client.board()
            finally:
                await client.aclose()

        with self.assertRaises(httpx.HTTPStatusError):
            asyncio.run(run())


class CogTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name)
        self.channel = FakeChannel(name="🔴・overtime-live")
        self.client = FakeClient()
        self.clock = Clock()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _cog(
        self,
        channel: FakeChannel | None = None,
        panels: tuple[str, ...] = STATUS_PANELS,
        extras: tuple[str, ...] = DEFAULT_STATUS_EXTRAS,
        interval: int = 60,
    ) -> LiveStatusCog:
        bot = _bot(self.data_dir, channel if channel is not None else self.channel, panels, extras, interval)
        return LiveStatusCog(bot, client=self.client, clock=self.clock)  # type: ignore[arg-type]

    def _saved(self) -> dict[str, Any]:
        return json.loads((self.data_dir / "helper" / "live_status.json").read_text(encoding="utf-8"))

    async def test_first_tick_posts_one_layout_card_and_saves_its_id(self) -> None:
        cog = self._cog()
        await cog.tick()
        self.assertEqual(len(self.channel.sent), 1)
        view = self.channel.sent[0]
        self.assertTrue(view.has_components_v2())
        container = _container(view)
        self.assertEqual(container.accent_colour, 0x23A55A)
        text = _text(view)
        for part in ("## 🟢 Overtime is online", "📅 **1** game played today · **1** this week", "### 📊 Server stats",
                     "### 🏒 On the ice",
                     "### 🚪 Open lobbies", "### ✅ Recent results", "### 🏆 Leaderboard", "### ⭐ This week"):
            self.assertIn(part, text)
        self.assertTrue(text.endswith(f"\n-# Updated <t:{int(NOW)}:R>"))
        self.assertNotIn("web API only", text)
        buttons = [i for i in view.walk_children() if isinstance(i, discord.ui.Button)]
        self.assertEqual([(b.label, b.url) for b in buttons], [("Full leaderboard", "https://example.com/board")])
        separators = [i for i in view.walk_children() if isinstance(i, discord.ui.Separator)]
        # A divider between the six sections; a blank gap between "On the ice" and "Open lobbies".
        self.assertEqual([s.visible for s in separators], [True, True, False, True, True, True])
        self.assertTrue(all(s.spacing is discord.SeparatorSpacing.large for s in separators))
        self.assertEqual(self._saved()["message_id"], 1001)
        self.assertEqual(self._saved()["layout"], LAYOUT_VERSION)
        self.assertEqual(self._saved()["status"], STATE_UP)

    async def test_edits_every_minute_so_updated_stays_current(self) -> None:
        cog = self._cog()
        await cog.tick()
        self.clock.now += 60
        self.client.history_data = [_match(live=180), _finished()]  # same game, a minute later
        await cog.tick()
        self.assertEqual(len(self.channel.edits), 1)
        self.assertIn(f"-# Updated <t:{int(NOW) + 60}:R>", _text(self.channel.edits[0][1]))

    async def test_fast_checks_edit_on_change_or_after_a_minute(self) -> None:
        cog = self._cog(interval=30)
        await cog.tick()
        self.clock.now += 30
        await cog.tick()
        self.assertEqual(self.channel.edits, [])
        self.client.lobby_data = []
        self.clock.now += 30
        await cog.tick()
        self.assertEqual(len(self.channel.edits), 1)
        self.assertNotIn("Open lobbies", _text(self.channel.edits[0][1]))

    async def test_deleted_message_is_posted_again(self) -> None:
        cog = self._cog()
        await cog.tick()
        self.channel.messages.clear()
        await cog.tick(force=True)
        self.assertEqual(len(self.channel.sent), 2)
        self.assertEqual(self._saved()["message_id"], 1002)

    async def test_old_embed_panel_is_replaced_by_a_new_post(self) -> None:
        store = PanelStore(self.data_dir / "helper" / "live_status.json")
        await store.save(PanelState(channel_id=CHANNEL_ID, message_id=900, status=STATE_UP, since=NOW - 50))
        (self.data_dir / "helper" / "live_status.json").write_text(
            json.dumps({"channel_id": CHANNEL_ID, "message_id": 900, "status": "up", "since": NOW - 50}),
            encoding="utf-8",
        )  # the file as the embed version wrote it: no "layout"
        self.channel.messages[900] = "old embeds"
        cog = self._cog()
        self.assertEqual(cog.state.layout, 0)
        await cog.tick()
        self.assertEqual(self.channel.edits, [])
        self.assertEqual(len(self.channel.sent), 1)
        self.assertEqual(self.channel.deleted, [900])
        self.assertEqual((self._saved()["message_id"], self._saved()["layout"]), (1001, LAYOUT_VERSION))
        self.assertEqual(cog.state.since, NOW - 50)  # the status history is kept

    async def test_failed_post_keeps_the_old_panel(self) -> None:
        (self.data_dir / "helper").mkdir(parents=True)
        (self.data_dir / "helper" / "live_status.json").write_text(
            json.dumps({"channel_id": CHANNEL_ID, "message_id": 900, "status": "up"}), encoding="utf-8"
        )
        self.channel.messages[900] = "old embeds"
        self.channel.send_error = _http_error(discord.HTTPException, 500)
        cog = self._cog()
        await cog.tick()
        self.assertIn(900, self.channel.messages)
        self.assertIn("Discord post failed: HTTP 500", cog.status_line())

    async def test_edit_limit_on_old_message_reposts_and_slows_down(self) -> None:
        cog = self._cog()
        await cog.tick()
        self.channel.edit_error = _http_error(discord.HTTPException, 429, OLD_MESSAGE_EDIT_LIMIT)
        self.clock.now += 60
        await cog.tick()
        self.assertEqual(len(self.channel.sent), 2)
        self.assertEqual(self.channel.deleted, [1001])
        self.assertIn("refreshing every 10 minutes", cog.status_line())
        self.channel.edit_error = None
        self.clock.now += 60
        await cog.tick()  # unchanged data: no edit while slowed down
        self.assertEqual(self.channel.edits, [])
        self.client.lobby_data = []
        self.clock.now += 60
        await cog.tick()  # a change is still shown at once
        self.assertEqual(len(self.channel.edits), 1)

    async def test_edit_stuck_in_a_rate_limit_is_cancelled_and_reposted(self) -> None:
        cog = self._cog()
        await cog.tick()
        self.channel.edit_hangs = True
        self.clock.now += 60
        with patch("market_digest_bot.helper.panel.EDIT_TIMEOUT_SECONDS", 0.01):
            await cog.tick()
        self.assertEqual(len(self.channel.sent), 2)
        self.assertEqual(self.channel.deleted, [1001])
        self.assertIn("refreshing every 10 minutes", cog.status_line())
        self.assertFalse(cog._lock.locked())

    async def test_down_needs_two_failed_ticks_in_a_row(self) -> None:
        cog = self._cog()
        await cog.tick()
        self.client.fail_all()
        self.clock.now += 60
        await cog.tick()
        self.assertEqual(cog.state.status, STATE_UP)
        self.clock.now += 60
        await cog.tick()
        self.assertEqual(cog.state.status, STATE_DOWN)
        self.assertEqual(cog.state.since, self.clock.now)
        last = self.channel.edits[-1][1]
        self.assertEqual(_container(last).accent_colour, 0xF23F43)
        text = _text(last)
        self.assertIn("## 🔴 Overtime is unreachable", text)
        self.assertIn("Player1", text)  # the last good leaderboard stays up
        self.assertIn("Not updated since", text)
        self.assertIn("Bravo", text)  # results are history, so they stay too
        self.assertIn("failing: board: ConnectError", cog.status_line())

    async def test_source_that_keeps_failing_is_not_shown_as_live(self) -> None:
        cog = self._cog()
        await cog.tick()
        self.client.history_data = httpx.ReadTimeout("slow")
        self.clock.now += 60
        await cog.tick()
        self.assertIn("Alpha", cog.render(checked_at=None).blocks[2][0])  # one miss keeps the last data
        self.clock.now += 60
        await cog.tick()
        (header,), (stats,), (live, waiting), *_ = cog.render(checked_at=None).blocks
        self.assertTrue(header.endswith("📅 **–** games played today · **–** this week"))
        self.assertIn("**–** players online now", stats)
        self.assertIn("**–** goals scored", stats)
        self.assertIn("Live games come back", live)
        self.assertNotIn("Alpha", live)
        self.assertIn("Host", waiting)
        self.client.history_data = [_match()]
        self.clock.now += 60
        await cog.tick()
        self.assertIn("Alpha", cog.render(checked_at=None).blocks[2][0])

    async def test_server_stats_from_standings_lobbies_and_live_games(self) -> None:
        self.client.standings = [{"pid": "a", "played": 3, "gf": 5}, {"pid": "b", "played": 2, "gf": 7}]
        cog = self._cog()
        await cog.tick()
        stats = cog.render(checked_at=None).blocks[1][0]
        self.assertIn("👥 **3** players online now", stats)  # two on the ice, one waiting in a lobby
        self.assertIn("**2** players since the server opened", stats)
        self.assertIn("🚨 **12** goals scored", stats)

    async def test_discord_error_shows_in_status_line(self) -> None:
        cog = self._cog()
        await cog.tick()
        self.channel.edit_error = _http_error(discord.HTTPException, 500)
        await cog.tick(force=True)
        self.assertIn("Discord edit failed: HTTP 500", cog.status_line())
        self.channel.edit_error = None
        await cog.tick(force=True)
        self.assertNotIn("Discord", cog.status_line())

    async def test_partial_failure_is_orange(self) -> None:
        cog = self._cog()
        self.client.lobby_data = httpx.ReadTimeout("slow")
        await cog.tick()
        await cog.tick()
        self.assertEqual(cog.state.status, STATE_PARTIAL)
        self.assertEqual(cog.render(checked_at=None).colour, 0xF0B232)

    async def test_channel_outside_helper_guilds_turns_the_panel_off(self) -> None:
        cog = self._cog(channel=FakeChannel(guild_id=999))
        await cog.tick()
        self.assertIn("HELPER_GUILD_IDS", cog.disabled)
        self.assertTrue(cog.status_line().startswith("off:"))

    async def test_missing_channel_turns_the_panel_off(self) -> None:
        bot = _bot(self.data_dir, None)
        cog = LiveStatusCog(bot, client=self.client, clock=self.clock)  # type: ignore[arg-type]
        await cog.tick()
        self.assertIn("not found", cog.disabled)

    async def test_forbidden_send_turns_the_panel_off(self) -> None:
        self.channel.send_error = _http_error(discord.Forbidden, 403)
        cog = self._cog()
        await cog.tick()
        self.assertIn("no permission", cog.disabled)
        await cog.tick()
        self.assertEqual(self.channel.sent, [])

    async def test_panels_setting_picks_the_sections(self) -> None:
        cog = self._cog(panels=("live", "results"))
        await cog.tick()
        view = self.channel.sent[0]
        text = _text(view)
        self.assertTrue(text.startswith("### 🏒 On the ice"))
        self.assertIn("### ✅ Recent results", text)
        self.assertNotIn("Leaderboard", text)
        self.assertTrue(text.endswith(f"\n-# Updated <t:{int(NOW)}:R>"))
        self.assertNotIn("This week", text)  # highlights belong to the board
        self.assertFalse(any(isinstance(i, discord.ui.Button) for i in view.walk_children()))

    async def test_no_results_section_without_results(self) -> None:
        self.client.history_data = [_match()]
        cog = self._cog()
        await cog.tick()
        self.assertNotIn("Recent results", _text(self.channel.sent[0]))

    async def test_maxed_out_panel_fits_discord_limits(self) -> None:
        long = "N" * 40
        team = [{"pid": f"p{i}", "name": f"{long}{i}", "side": i % 2} for i in range(12)]
        sides = [{"side": s, "pids": [p["pid"] for p in team if p["side"] == s], "score": 10 - s, "won": s == 0}
                 for s in (0, 1)]
        big_result = {"claims": {}, "players": team, "mode": "chel_6v6", "forfeit": None, "deltas": None,
                      "result": {"status": "confirmed", "sides": sides, "left": "p1", "forfeit": True}}
        self.client.history_data = [
            *[{**_match(i, players=team), "rules": "5 min · Full sim"} for i in range(1, 12)],
            *[{**big_result, "id": 100 + i, "started": NOW - 3000 - i} for i in range(RESULTS_SHOWN + 1)],
        ]
        self.client.lobby_data = [_lobby(code=f"C{i:04d}", host=long) for i in range(12)]
        board = _board(10)
        for player in board["players"]:
            player["name"] = long
        board["highlights"] = [{"title": long, "name": long, "value": "x" * 60} for _ in range(8)]
        self.client.board_data = board
        cog = self._cog()
        await cog.tick()
        view = self.channel.sent[0]
        self.assertLessEqual(view.content_length(), TEXT_BUDGET)
        self.assertLessEqual(view.total_children_count, 40)
        self.assertIn("more games", _text(view))
        self.assertIn("(forfeit) · <t:", _text(view))

    async def test_long_panel_drops_highlights_then_cuts_parts(self) -> None:
        cog = self._cog()
        await cog.tick()
        full = cog.render(checked_at=NOW)
        self.assertEqual(full.blocks[-1][0].splitlines()[0], "### ⭐ This week")
        with patch("market_digest_bot.helper.live_status.TEXT_BUDGET", full.text_length() - 1):
            smaller = cog.render(checked_at=NOW)
        self.assertLess(smaller.text_length(), full.text_length())
        self.assertNotIn("This week", "\n".join(part for block in smaller.blocks for part in block))
        with patch("market_digest_bot.helper.live_status.TEXT_BUDGET", 500):
            cut = cog.render(checked_at=NOW)  # past every fallback: each part is cut to its share
        parts = [part for block in cut.blocks for part in block]
        self.assertTrue(all(isinstance(block, tuple) for block in cut.blocks))
        self.assertTrue(all(isinstance(part, str) and len(part) <= 200 for part in parts))
        self.assertTrue(cut.blocks[-1][0].startswith("### 🏆 Leaderboard") and cut.blocks[-1][0].endswith("…"))

    async def test_saved_state_survives_restart_and_resets_on_new_channel(self) -> None:
        cog = self._cog()
        await cog.tick()
        again = self._cog()
        self.assertEqual((again.state.message_id, again.state.layout), (1001, LAYOUT_VERSION))
        self.assertEqual(again.state.status, STATE_UP)
        store = PanelStore(self.data_dir / "helper" / "live_status.json")
        await store.save(PanelState(channel_id=999, message_id=5, status=STATE_UP, since=NOW))
        moved = self._cog()
        self.assertIsNone(moved.state.message_id)
        self.assertEqual(moved.state.status, STATE_UNKNOWN)

    async def test_repost_is_owner_only_and_reposts(self) -> None:
        cog = self._cog()
        await cog.tick()
        stranger = _interaction(user_id=1)
        await LiveStatusCog.status_panel_repost.callback(cog, stranger)
        stranger.response.send_message.assert_awaited_once()
        self.assertEqual(len(self.channel.sent), 1)

        owner = _interaction(user_id=OWNER_ID)
        await LiveStatusCog.status_panel_repost.callback(cog, owner)
        self.assertEqual(len(self.channel.sent), 2)
        self.assertNotIn(1001, self.channel.messages)
        self.assertIn("Posted in", owner.followup.send.await_args.args[0])

    async def test_unload_closes_the_client(self) -> None:
        cog = self._cog()
        await cog.cog_unload()
        self.assertTrue(self.client.closed)

    # --- Presence -------------------------------------------------------------

    async def test_presence_shows_live_counts_and_is_sent_only_on_change(self) -> None:
        cog = self._cog()
        await cog.tick()
        presence = cog.bot.change_presence
        activity = presence.await_args.kwargs["activity"]
        self.assertEqual((activity.type, activity.name), (discord.ActivityType.watching, "1 game · 1 lobby"))
        self.clock.now += 60
        await cog.tick()
        self.assertEqual(presence.await_count, 1)
        await cog.on_ready()  # a new gateway session drops the presence
        self.clock.now += 60
        await cog.tick()
        self.assertEqual(presence.await_count, 2)
        self.client.history_data, self.client.lobby_data = [], []
        self.clock.now += 60
        await cog.tick()
        self.assertEqual(presence.await_args.kwargs["activity"].name, "the rink · 12 ranked")

    async def test_presence_when_down_and_failure_is_harmless(self) -> None:
        cog = self._cog()
        cog.bot.change_presence.side_effect = RuntimeError("gateway")
        await cog.tick()
        self.assertEqual(len(self.channel.sent), 1)
        cog.bot.change_presence.side_effect = None
        self.client.fail_all()
        for _ in range(2):
            self.clock.now += 60
            await cog.tick()
        self.assertEqual(cog.bot.change_presence.await_args.kwargs["activity"].name, "Overtime · server down")

    async def test_presence_can_be_turned_off(self) -> None:
        cog = self._cog(extras=())
        await cog.tick()
        cog.bot.change_presence.assert_not_awaited()

    # --- Channel dot -----------------------------------------------------------

    async def test_channel_dot_is_off_by_default(self) -> None:
        cog = self._cog()
        await cog.tick()
        self.assertIsNone(cog._rename_task)
        self.assertEqual(self.channel.renames, [])

    async def test_channel_dot_follows_the_status_with_a_gap_between_renames(self) -> None:
        cog = self._cog(extras=("channel_dot",))
        await cog.tick()
        await cog._rename_task
        self.assertEqual(self.channel.renames, ["🟢・overtime-live"])
        self.client.fail_all()
        for _ in range(2):
            self.clock.now += 60
            await cog.tick()
        self.assertEqual(cog.state.status, STATE_DOWN)
        self.assertEqual(len(self.channel.renames), 1)  # too soon after the last rename
        self.clock.now = NOW + RENAME_GAP_SECONDS
        await cog.tick()
        await cog._rename_task
        self.assertEqual(self.channel.renames[-1], "🔴・overtime-live")

    async def test_channel_dot_without_permission_turns_only_the_dot_off(self) -> None:
        self.channel.rename_error = _http_error(discord.Forbidden, 403)
        cog = self._cog(extras=("channel_dot",))
        await cog.tick()
        await cog._rename_task
        self.assertIn("Manage Channels", cog.dot_off)
        self.assertIsNone(cog.disabled)
        self.assertIn("channel dot off", cog.status_line())
        self.clock.now += RENAME_GAP_SECONDS
        await cog.tick()
        self.assertTrue(cog._rename_task.done())
        self.assertEqual(len(self.channel.edits), 1)  # the panel keeps updating

    async def test_no_rename_while_the_state_is_unknown(self) -> None:
        self.client.fail_all()
        cog = self._cog(extras=("channel_dot",))
        await cog.tick()
        self.assertEqual(cog.state.status, STATE_UNKNOWN)
        self.assertIsNone(cog._rename_task)


def _interaction(*, user_id: int) -> MagicMock:
    interaction = MagicMock()
    interaction.user.id = user_id
    interaction.response.send_message = AsyncMock()
    interaction.response.defer = AsyncMock()
    interaction.followup.send = AsyncMock()
    return interaction


class BuildViewTests(unittest.TestCase):
    def test_view_has_no_timeout_and_no_callbacks(self) -> None:
        from market_digest_bot.helper.live_status import Panel

        view = build_view(Panel(0x23A55A, (("a",), ("b", "c")), (("Full leaderboard", "https://example.com/board"),), "-# f"))
        self.assertIsNone(view.timeout)
        self.assertFalse(view.is_dispatchable())
        self.assertEqual(_text(view), "a\nb\nc\n-# f")

    def test_sections_get_dividers_and_parts_get_blank_gaps(self) -> None:
        from market_digest_bot.helper.live_status import Panel

        view = build_view(Panel(0x23A55A, (("a",), ("b", "c"), ("d",)), (), "-# f"))
        kinds = [
            ("text", item.content) if isinstance(item, discord.ui.TextDisplay) else ("gap", item.visible, item.spacing)
            for item in _container(view).children
        ]
        large = discord.SeparatorSpacing.large
        self.assertEqual(kinds, [
            ("text", "a"), ("gap", True, large), ("text", "b"), ("gap", False, large), ("text", "c"),
            ("gap", True, large), ("text", "d"), ("text", "-# f"),
        ])


class BootTests(unittest.IsolatedAsyncioTestCase):
    """The real config -> HelperBot -> add_cog path, offline (no login)."""

    def _env(self, data_dir: str, **extra: str) -> dict[str, str]:
        return {
            "DISCORD_TOKEN": "test-token",
            "ANTHROPIC_API_KEY": "test-key",
            "HELPER_OWNER_ID": str(OWNER_ID),
            "HELPER_GUILD_IDS": str(GUILD_ID),
            "DATA_DIR": data_dir,
            **extra,
        }

    async def _status_text(self, bot: Any) -> str:
        from market_digest_bot.helper.bot import HelperCog

        interaction = _interaction(user_id=1)
        await HelperCog.helper_status.callback(HelperCog(bot), interaction)
        return interaction.response.send_message.await_args.args[0]

    async def test_panel_cog_registers_on_the_real_bot(self) -> None:
        from market_digest_bot.helper.bot import HelperBot
        from market_digest_bot.helper.config import HelperConfig

        with tempfile.TemporaryDirectory() as tmp:
            env = self._env(tmp, HELPER_STATUS_CHANNEL_ID=str(CHANNEL_ID), HELPER_OVERTIME_URL="https://example.com",
                            HELPER_STATUS_EXTRAS="presence,channel_dot")
            with patch("market_digest_bot.helper.config.load_helper_env"), patch.dict(os.environ, env, clear=True):
                config = HelperConfig.from_env()
            self.assertEqual(config.status_channel_id, CHANNEL_ID)
            self.assertEqual(config.status_extras, ("presence", "channel_dot"))
            self.assertEqual(config.status_timezone, "Europe/Bratislava")
            bot = HelperBot(config)
            # Card text is player-chosen and, unlike embeds, could ping: the bot-wide default must block it.
            self.assertFalse(bot.allowed_mentions.everyone or bot.allowed_mentions.roles or bot.allowed_mentions.users)
            async with bot:
                cog = LiveStatusCog(bot)
                await bot.add_cog(cog, guilds=bot._guild_objects)
                self.assertIs(bot.get_cog("LiveStatusCog"), cog)
                command = bot.tree.get_command("status_panel_repost", guild=discord.Object(id=GUILD_ID))
                self.assertIsNotNone(command)
                self.assertTrue(cog._update_loop.is_running())
                self.assertIn("**Overtime panel:** <#222>", await self._status_text(bot))
            self.assertTrue(cog.client._client.is_closed)
            self.assertFalse(cog._update_loop.is_running())

    async def test_panel_is_off_without_the_keys(self) -> None:
        from market_digest_bot.helper.bot import HelperBot
        from market_digest_bot.helper.config import HelperConfig

        with tempfile.TemporaryDirectory() as tmp:
            with patch("market_digest_bot.helper.config.load_helper_env"), patch.dict(
                os.environ, self._env(tmp), clear=True
            ):
                config = HelperConfig.from_env()
            self.assertIsNone(config.status_channel_id)
            bot = HelperBot(config)
            self.assertIsNone(bot.get_cog("LiveStatusCog"))
            self.assertIn("**Overtime panel:** off", await self._status_text(bot))
            await bot.close()


class ConfigTests(unittest.TestCase):
    def _parse(self, env: dict[str, str]) -> tuple[Any, ...]:
        with patch.dict(os.environ, env, clear=True):
            return parse_status_settings()

    def test_unset_means_off(self) -> None:
        self.assertEqual(self._parse({}), (None, None, 60, STATUS_PANELS, ("presence",)))

    def test_parses_all_keys(self) -> None:
        result = self._parse({
            "HELPER_STATUS_CHANNEL_ID": "222",
            "HELPER_OVERTIME_URL": "https://example.com/",
            "HELPER_STATUS_INTERVAL_SECONDS": "45",
            "HELPER_STATUS_PANELS": "board, status",
            "HELPER_STATUS_EXTRAS": "channel_dot,presence",
        })
        self.assertEqual(result, (222, "https://example.com", 45, ("status", "board"), ("presence", "channel_dot")))

    def test_extras_default_and_none(self) -> None:
        base = {"HELPER_STATUS_CHANNEL_ID": "222", "HELPER_OVERTIME_URL": "https://example.com"}
        self.assertEqual(self._parse(base)[3:], (STATUS_PANELS, ("presence",)))
        self.assertEqual(self._parse({**base, "HELPER_STATUS_EXTRAS": "none"})[4], ())
        self.assertEqual(self._parse({**base, "HELPER_STATUS_EXTRAS": ""})[4], ("presence",))

    def test_bad_values_raise(self) -> None:
        base = {"HELPER_STATUS_CHANNEL_ID": "222", "HELPER_OVERTIME_URL": "https://example.com"}
        for env in (
            {"HELPER_STATUS_CHANNEL_ID": "222"},
            {"HELPER_OVERTIME_URL": "https://example.com"},
            {**base, "HELPER_OVERTIME_URL": "example.com"},
            {**base, "HELPER_STATUS_CHANNEL_ID": "abc"},
            {**base, "HELPER_STATUS_INTERVAL_SECONDS": "10"},
            {**base, "HELPER_STATUS_PANELS": "status,scores"},
            {**base, "HELPER_STATUS_PANELS": ","},
            {**base, "HELPER_STATUS_PANELS": "none"},
            {**base, "HELPER_STATUS_EXTRAS": "presence,confetti"},
        ):
            with self.subTest(env=env), self.assertRaises(ConfigError):
                self._parse(env)

    def test_timezone_default_and_bad_value(self) -> None:
        def parse(env: dict[str, str]) -> str:
            with patch.dict(os.environ, env, clear=True):
                return parse_status_timezone()

        self.assertEqual(parse({}), "Europe/Bratislava")
        self.assertEqual(parse({"HELPER_STATUS_TIMEZONE": " America/Toronto "}), "America/Toronto")
        for bad in ("Mars/Olympus", "../etc/passwd"):
            with self.subTest(bad=bad), self.assertRaises(ConfigError):
                parse({"HELPER_STATUS_TIMEZONE": bad})


if __name__ == "__main__":
    unittest.main()


class ServerStatsTests(unittest.TestCase):
    def _dropin(self) -> dict[str, Any]:
        """A 3v3 team game won 4-1: each teammate's score is the team's."""
        players = [{"pid": f"p{i}", "name": f"P{i}", "side": 0 if i < 3 else 1} for i in range(6)]
        scores = {f"p{i}": 4 if i < 3 else 1 for i in range(6)}
        return {"id": 9, "mode": "chel_dropin3", "players": players, "result": {"status": "confirmed", "scores": scores}}

    def test_totals_count_players_with_games_and_each_team_goal_once(self) -> None:
        standings = [{"pid": f"p{i}", "played": 1, "gf": 4 if i < 3 else 1} for i in range(6)]
        standings += [{"pid": "a", "played": 1, "gf": 0}, {"pid": "b", "played": 1, "gf": 4},
                      {"pid": "c", "played": 0, "gf": 0}]
        totals = server_totals(standings, [self._dropin(), _finished(), _match()])
        self.assertEqual(totals, ServerTotals(players=8, goals=4 + 1 + 4))

    def test_ones_games_keep_every_players_goals(self) -> None:
        match = {"players": [{"pid": "x", "side": 0}, {"pid": "y", "side": 1}, {"pid": "z", "side": 2}],
                 "result": {"status": "confirmed", "scores": {"x": 0, "y": 2, "z": 1}}}
        standings = [{"pid": k, "played": 1, "gf": g} for k, g in (("x", 0), ("y", 2), ("z", 1))]
        self.assertEqual(server_totals(standings, [match]).goals, 3)

    def test_no_standings_is_unknown(self) -> None:
        self.assertIsNone(server_totals(None, [_finished()]))

    def test_online_now_adds_live_players_and_lobby_seats(self) -> None:
        games = live_games([_match()], {}, NOW)
        self.assertEqual(online_now(games, [_lobby(), {"players": 3}, {"players": None}]), 2 + 1 + 3)
        self.assertEqual(online_now([], []), 0)
        self.assertIsNone(online_now(None, []))

    def test_render_has_three_rows(self) -> None:
        text = render_stats(1, ServerTotals(players=1234, goals=1))
        self.assertEqual(text.splitlines(), [
            "### 📊 Server stats",
            "👥 **1** player online now",
            "🧑‍🤝‍🧑 **1,234** players since the server opened",
            "🚨 **1** goal scored",
        ])
        self.assertIn("**–** goals scored", render_stats(None, None))
