"""Recolour NHL team roles so they stay readable on Discord's dark theme.

Keeps each team's hue and saturation, raises lightness only as far as needed to
reach a minimum contrast ratio against the dark chat background.

    python scripts/recolor_team_roles.py                 # dry run (default)
    python scripts/recolor_team_roles.py --apply         # write changes
    python scripts/recolor_team_roles.py --revert FILE   # restore a backup

Token comes from DISCORD_TOKEN in the environment or --env-file (default .env).
The bot needs Manage Roles and its role must sit above the team roles.
"""

from __future__ import annotations

import argparse
import asyncio
import colorsys
import json
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path

import discord

# Discord dark theme chat background; the worst case for light-ish text colours.
BACKGROUND = "313338"
DEFAULT_MIN_CONTRAST = 4.0
# Navy teams whose secondary colour is used so they stay distinct from the other navy teams.
PREFER_TABLE = {"EDM", "FLA"}

# abbr, full name, nickname, display colour (primary, or the brighter accent when the
# primary is black/white/near-black and would be invisible on dark).
TEAMS: list[tuple[str, str, str, str]] = [
    ("ANA", "Anaheim Ducks", "Ducks", "F47A38"),
    ("BOS", "Boston Bruins", "Bruins", "FFB81C"),
    ("BUF", "Buffalo Sabres", "Sabres", "003087"),
    ("CGY", "Calgary Flames", "Flames", "C8102E"),
    ("CAR", "Carolina Hurricanes", "Hurricanes", "CC0000"),
    ("CHI", "Chicago Blackhawks", "Blackhawks", "CF0A2C"),
    ("COL", "Colorado Avalanche", "Avalanche", "6F263D"),
    ("CBJ", "Columbus Blue Jackets", "Blue Jackets", "002654"),
    ("DAL", "Dallas Stars", "Stars", "006847"),
    ("DET", "Detroit Red Wings", "Red Wings", "CE1126"),
    ("EDM", "Edmonton Oilers", "Oilers", "FF4C00"),
    ("FLA", "Florida Panthers", "Panthers", "C8102E"),
    ("LAK", "Los Angeles Kings", "Kings", "A2AAAD"),
    ("MIN", "Minnesota Wild", "Wild", "154734"),
    ("MTL", "Montreal Canadiens", "Canadiens", "AF1E2D"),
    ("NSH", "Nashville Predators", "Predators", "FFB81C"),
    ("NJD", "New Jersey Devils", "Devils", "CE1126"),
    ("NYI", "New York Islanders", "Islanders", "00539B"),
    ("NYR", "New York Rangers", "Rangers", "0038A8"),
    ("OTT", "Ottawa Senators", "Senators", "C52032"),
    ("PHI", "Philadelphia Flyers", "Flyers", "F74902"),
    ("PIT", "Pittsburgh Penguins", "Penguins", "FCB514"),
    ("SJS", "San Jose Sharks", "Sharks", "006D75"),
    ("SEA", "Seattle Kraken", "Kraken", "99D9D9"),
    ("STL", "St. Louis Blues", "Blues", "002F87"),
    ("TBL", "Tampa Bay Lightning", "Lightning", "002868"),
    ("TOR", "Toronto Maple Leafs", "Maple Leafs", "00205B"),
    ("UTA", "Utah Mammoth", "Mammoth", "6CACE4"),
    ("VAN", "Vancouver Canucks", "Canucks", "00205B"),
    ("VGK", "Vegas Golden Knights", "Golden Knights", "B4975A"),
    ("WSH", "Washington Capitals", "Capitals", "C8102E"),
    ("WPG", "Winnipeg Jets", "Jets", "041E42"),
]
# Extra spellings a role might use.
EXTRA_ALIASES: dict[str, list[str]] = {
    "UTA": ["Utah Hockey Club"],
    "TOR": ["Leafs"],
    "STL": ["Saint Louis Blues"],
    "MTL": ["Montréal Canadiens", "Habs"],
    "TBL": ["TB Lightning"],
    "VGK": ["Vegas Knights", "Knights"],
    "LAK": ["LA Kings"],
    "NJD": ["NJ Devils"],
    "SJS": ["SJ Sharks"],
}
# Abbreviation spellings that differ from the NHL codes.
ABBR_ALIASES: dict[str, list[str]] = {
    "LAK": ["LA"],
    "NJD": ["NJ"],
    "SJS": ["SJ"],
    "TBL": ["TB"],
    "VGK": ["LV"],
    "MTL": ["MON"],
    "WSH": ["WAS"],
}


# ---------------------------------------------------------------- colour maths


def _linear(channel: float) -> float:
    return channel / 12.92 if channel <= 0.03928 else ((channel + 0.055) / 1.055) ** 2.4


def luminance(rgb: tuple[int, int, int]) -> float:
    r, g, b = (_linear(c / 255) for c in rgb)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast(a: tuple[int, int, int], b: tuple[int, int, int]) -> float:
    la, lb = luminance(a), luminance(b)
    hi, lo = max(la, lb), min(la, lb)
    return (hi + 0.05) / (lo + 0.05)


def hex_to_rgb(value: str) -> tuple[int, int, int]:
    value = value.lstrip("#")
    return int(value[0:2], 16), int(value[2:4], 16), int(value[4:6], 16)


def rgb_to_hex(rgb: tuple[int, int, int]) -> str:
    return "{:02X}{:02X}{:02X}".format(*rgb)


def brighten_for_dark(
    hex_colour: str, *, background: str = BACKGROUND, min_contrast: float = DEFAULT_MIN_CONTRAST
) -> str:
    """Keep the hue; raise brightness first, then desaturate only as far as needed.

    That gives the most vivid colour of the same hue that still reaches min_contrast,
    instead of the pastel you get from pushing HSL lightness. Colours that already
    pass are returned unchanged.
    """
    rgb = hex_to_rgb(hex_colour)
    bg = hex_to_rgb(background)
    if contrast(rgb, bg) >= min_contrast:
        return rgb_to_hex(rgb)
    h, s, v = colorsys.rgb_to_hsv(*(c / 255 for c in rgb))

    def to_rgb(sat: float, val: float) -> tuple[int, int, int]:
        r, g, b = colorsys.hsv_to_rgb(h, sat, val)
        return round(r * 255), round(g * 255), round(b * 255)

    while v < 1.0:  # step 1: brighten at the original saturation
        v = min(1.0, v + 0.005)
        if contrast(to_rgb(s, v), bg) >= min_contrast:
            return rgb_to_hex(to_rgb(s, v))
    while s > 0.0:  # step 2: at full brightness, desaturate minimally
        s = max(0.0, s - 0.005)
        if contrast(to_rgb(s, 1.0), bg) >= min_contrast:
            return rgb_to_hex(to_rgb(s, 1.0))
    return "FFFFFF"


# ---------------------------------------------------------------- role matching


def normalise(text: str) -> str:
    """Lowercase, drop accents/emoji/punctuation, collapse spaces."""
    text = text.lower().replace("é", "e")
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return text.strip()


def _contains_phrase(haystack: str, phrase: str) -> bool:
    return re.search(rf"(?:^| ){re.escape(phrase)}(?: |$)", haystack) is not None


def match_team(role_name: str) -> list[str]:
    """Return abbreviations of every team this role name could mean."""
    name = normalise(role_name)
    hits: list[str] = []
    for abbr, full, nick, _ in TEAMS:
        phrases = [normalise(full), normalise(nick)] + [normalise(a) for a in EXTRA_ALIASES.get(abbr, [])]
        abbrs = [abbr.lower()] + [a.lower() for a in ABBR_ALIASES.get(abbr, [])]
        if any(_contains_phrase(name, p) for p in phrases) or name in abbrs:
            hits.append(abbr)
    return hits


# ---------------------------------------------------------------- planning


@dataclass
class Change:
    role_id: int
    role_name: str
    abbr: str
    old: str
    new: str
    old_contrast: float
    new_contrast: float
    editable: bool
    note: str = ""
    source: str = "existing"


def pick_base(current: int, table_colour: str, *, use_existing: bool) -> tuple[str, str]:
    """Colour to brighten: the role's own colour, unless it is black/grey/unset."""
    if not use_existing or current == 0:
        return table_colour, "table"
    _, lightness, saturation = colorsys.rgb_to_hls(*(c / 255 for c in hex_to_rgb(f"{current:06X}")))
    if saturation < 0.1 and lightness < 0.25:  # near-black has no hue to keep
        return table_colour, "table"
    return f"{current:06X}", "existing"


def plan_changes(
    roles: list[tuple[int, str, int, bool, int]],
    *,
    bot_top_position: int,
    min_contrast: float,
    use_existing: bool = True,
) -> tuple[list[Change], list[str], list[str], list[str]]:
    """roles: (id, name, current_colour_int, managed, position).

    Returns (changes, ambiguous, missing teams, unmatched role names)."""
    bg = hex_to_rgb(BACKGROUND)
    changes: list[Change] = []
    ambiguous: list[str] = []
    unmatched: list[str] = []
    seen: dict[str, str] = {}
    team_colour = {abbr: colour for abbr, _, _, colour in TEAMS}
    for role_id, name, current, managed, position in roles:
        if managed or name == "@everyone":
            continue
        hits = match_team(name)
        if not hits:
            unmatched.append(name)
            continue
        if len(hits) > 1:
            ambiguous.append(f"{name!r} matches {', '.join(hits)}")
            continue
        abbr = hits[0]
        seen[abbr] = name
        base, source = pick_base(current, team_colour[abbr], use_existing=use_existing and abbr not in PREFER_TABLE)
        new = brighten_for_dark(base, min_contrast=min_contrast)
        old = f"{current:06X}"
        editable = position < bot_top_position
        changes.append(
            Change(
                role_id=role_id,
                role_name=name,
                abbr=abbr,
                old=old,
                new=new,
                old_contrast=contrast(hex_to_rgb(old), bg),
                new_contrast=contrast(hex_to_rgb(new), bg),
                editable=editable,
                note="" if editable else "ABOVE BOT ROLE - cannot edit",
                source=source,
            )
        )
    missing = [f"{abbr} ({full})" for abbr, full, _, _ in TEAMS if abbr not in seen]
    return changes, ambiguous, missing, unmatched


def print_report(
    changes: list[Change], ambiguous: list[str], missing: list[str], unmatched: list[str]
) -> None:
    print(f"{'role':<28}{'team':<6}{'old':<8}{'cr':>5}  {'new':<8}{'cr':>5}")
    for c in sorted(changes, key=lambda c: c.abbr):
        flag = f"  <-- {c.note}" if c.note else ("  (table colour)" if c.source == "table" else "")
        print(
            f"{c.role_name[:27]:<28}{c.abbr:<6}{c.old:<8}{c.old_contrast:>5.1f}  "
            f"{c.new:<8}{c.new_contrast:>5.1f}{flag}"
        )
    if ambiguous:
        print("\nAmbiguous (skipped):", *ambiguous, sep="\n  ")
    if missing:
        print("\nNo role found for:", *missing, sep="\n  ")
        print("\nRoles not matched to any team:", ", ".join(unmatched) or "-")


# ---------------------------------------------------------------- discord I/O


def load_token(env_file: Path) -> str:
    token = os.getenv("DISCORD_TOKEN", "").strip()
    if token:
        return token
    if env_file.is_file():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            key, _, value = line.partition("=")
            if key.strip() == "DISCORD_TOKEN":
                return value.strip().strip("'\"")
    sys.exit("DISCORD_TOKEN not found in environment or --env-file.")


async def run(args: argparse.Namespace) -> None:
    client = discord.Client(intents=discord.Intents.default())
    done = asyncio.Event()

    @client.event
    async def on_ready() -> None:
        try:
            await work(client, args)
        except SystemExit as exc:  # sys.exit() inside a discord.py event would only print a traceback
            print(exc.code)
        finally:
            done.set()
            await client.close()

    async with client:
        await client.login(load_token(Path(args.env_file)))
        connect = asyncio.create_task(client.connect(reconnect=False))
        await done.wait()
        await connect


async def work(client: discord.Client, args: argparse.Namespace) -> None:
    guilds = [g for g in client.guilds if args.guild_id in (None, g.id)]
    if len(guilds) != 1:
        names = ", ".join(f"{g.name} ({g.id})" for g in client.guilds)
        sys.exit(f"Pass --guild-id; bot is in: {names}")
    guild = guilds[0]
    me = guild.me
    print(f"Guild: {guild.name} ({guild.id}); bot top role position {me.top_role.position}")
    if args.apply and not me.guild_permissions.manage_roles:
        sys.exit("Bot lacks Manage Roles in this guild (use the token of a bot that has it).")
    if not me.guild_permissions.manage_roles:
        print("Note: this bot lacks Manage Roles, so --apply would fail with this token.")

    if args.revert:
        backup = json.loads(Path(args.revert).read_text(encoding="utf-8"))
        for item in backup["roles"]:
            role = guild.get_role(item["id"])
            if role is None:
                print(f"skip {item['name']}: role gone")
                continue
            if args.apply:
                await role.edit(colour=discord.Colour(int(item["old"], 16)), reason="Revert team role colours")
            print(f"{'reverted' if args.apply else 'would revert'} {role.name} -> {item['old']}")
        if not args.apply:
            print("\nDry run. Add --apply to revert.")
        return

    # If a backup exists, brighten the ORIGINAL colours, not ones this script already changed.
    backup_file = Path(args.backup_dir) / f"role_colors_backup_{guild.id}.json"
    originals: dict[int, int] = {}
    if backup_file.exists():
        saved = json.loads(backup_file.read_text(encoding="utf-8"))
        originals = {item["id"]: int(item["old"], 16) for item in saved["roles"]}
        print(f"Using original colours from {backup_file}")
    roles = [(r.id, r.name, originals.get(r.id, r.colour.value), r.managed, r.position) for r in guild.roles]
    changes, ambiguous, missing, unmatched = plan_changes(
        roles,
        bot_top_position=me.top_role.position,
        min_contrast=args.min_contrast,
        use_existing=not args.table_colours,
    )
    print_report(changes, ambiguous, missing, unmatched)
    todo = [c for c in changes if c.editable and c.old.upper() != c.new.upper()]
    print(f"\n{len(todo)} role(s) to change.")
    if not args.apply:
        print("Dry run. Add --apply to write changes.")
        return

    backup_path = Path(args.backup_dir) / f"role_colors_backup_{guild.id}.json"
    backup_path.parent.mkdir(parents=True, exist_ok=True)
    if not backup_path.exists():  # never overwrite the original colours with already-edited ones
        backup_path.write_text(
            json.dumps(
                {"guild": guild.id, "roles": [{"id": c.role_id, "name": c.role_name, "old": c.old} for c in changes]},
                indent=2,
            ),
            encoding="utf-8",
        )
        print(f"Backup written: {backup_path}")
    else:
        print(f"Backup already exists, kept: {backup_path}")
    for c in todo:
        role = guild.get_role(c.role_id)
        await role.edit(colour=discord.Colour(int(c.new, 16)), reason="Readable team colours on dark theme")
        print(f"edited {c.role_name}: {c.old} -> {c.new}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="write changes (default: dry run)")
    parser.add_argument("--guild-id", type=int)
    parser.add_argument("--min-contrast", type=float, default=DEFAULT_MIN_CONTRAST)
    parser.add_argument("--table-colours", action="store_true", help="use the built-in team colours, ignore current ones")
    parser.add_argument("--env-file", default=".env")
    parser.add_argument("--backup-dir", default="data")
    parser.add_argument("--revert", metavar="BACKUP_JSON", help="restore colours from a backup file")
    asyncio.run(run(parser.parse_args()))


if __name__ == "__main__":
    main()
