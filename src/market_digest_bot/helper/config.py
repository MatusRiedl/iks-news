from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import load_dotenv

from ..config import ConfigError, _parse_positive_int

# Local runs keep both bots' settings side by side. `.env.helper` must win over
# `.env`, or a local helper would log in with the news bot's token. In Docker
# neither file is in the image; compose injects `.env.helper` as real env vars.
HELPER_ENV_FILE = Path(".env.helper")
_VALID_EFFORTS = ("low", "medium", "high", "xhigh", "max")
# Opus at high effort costs about twice Sonnet per token and thinks longer, so
# the daily cap is sized for it; the news bot keeps its own CLAUDE_MODEL.
DEFAULT_HELPER_MODEL = "claude-opus-5-5"
DEFAULT_HELPER_EFFORT = "high"
DEFAULT_DAILY_BUDGET_USD = 6.0
# Overtime server panel: one channel message kept up to date from the server's public API.
STATUS_PANELS = ("status", "live", "results", "board")
# Optional extras of the panel: the bot's presence shows the live counts; the channel name's
# leading dot follows the status (needs Manage Channels, so it is opt-in).
STATUS_EXTRAS = ("presence", "channel_dot")
DEFAULT_STATUS_EXTRAS = ("presence",)
DEFAULT_STATUS_INTERVAL_SECONDS = 60
MIN_STATUS_INTERVAL_SECONDS = 30
# "Games played today" on the panel counts from midnight in this zone.
DEFAULT_STATUS_TIMEZONE = "Europe/Bratislava"


def load_helper_env() -> None:
    if HELPER_ENV_FILE.exists():
        load_dotenv(HELPER_ENV_FILE, override=True)


@dataclass(slots=True)
class HelperConfig:
    discord_token: str
    anthropic_api_key: str
    owner_id: int
    guild_ids: frozenset[int]
    model: str
    effort: str
    # Estimated USD per UTC day; 0 turns the cap off.
    daily_budget_usd: float
    refresh_hours: int
    github_token: str | None
    openai_api_key: str | None
    data_dir: Path
    # Overtime server panel; off while status_channel_id is None.
    status_channel_id: int | None = None
    overtime_url: str | None = None
    status_interval_seconds: int = DEFAULT_STATUS_INTERVAL_SECONDS
    status_panels: tuple[str, ...] = STATUS_PANELS
    status_extras: tuple[str, ...] = DEFAULT_STATUS_EXTRAS
    status_timezone: str = DEFAULT_STATUS_TIMEZONE

    @classmethod
    def from_env(cls) -> "HelperConfig":
        load_helper_env()

        discord_token = os.getenv("DISCORD_TOKEN", "").strip()
        anthropic_api_key = os.getenv("ANTHROPIC_API_KEY", "").strip()
        missing = [
            name
            for name, value in (
                ("DISCORD_TOKEN", discord_token),
                ("ANTHROPIC_API_KEY", anthropic_api_key),
                ("HELPER_OWNER_ID", os.getenv("HELPER_OWNER_ID", "").strip()),
                ("HELPER_GUILD_IDS", os.getenv("HELPER_GUILD_IDS", "").strip()),
            )
            if not value
        ]
        if missing:
            raise ConfigError(f"Helper bot is missing required settings: {', '.join(missing)}.")

        effort = os.getenv("HELPER_CLAUDE_EFFORT", DEFAULT_HELPER_EFFORT).strip().lower()
        if effort not in _VALID_EFFORTS:
            raise ConfigError(f"HELPER_CLAUDE_EFFORT must be one of {', '.join(_VALID_EFFORTS)}.")
        raw_budget = os.getenv("HELPER_DAILY_BUDGET_USD", str(DEFAULT_DAILY_BUDGET_USD)).strip()
        try:
            daily_budget_usd = float(raw_budget)
        except ValueError as exc:
            raise ConfigError("HELPER_DAILY_BUDGET_USD must be a number (0 turns the cap off).") from exc
        if daily_budget_usd < 0:
            raise ConfigError("HELPER_DAILY_BUDGET_USD must be a number (0 turns the cap off).")

        status_channel_id, overtime_url, status_interval_seconds, status_panels, status_extras = (
            parse_status_settings()
        )

        data_dir = Path(os.getenv("DATA_DIR", "data-helper")).expanduser()
        data_dir.mkdir(parents=True, exist_ok=True)

        return cls(
            discord_token=discord_token,
            anthropic_api_key=anthropic_api_key,
            owner_id=_parse_positive_int(os.getenv("HELPER_OWNER_ID", ""), variable_name="HELPER_OWNER_ID"),
            guild_ids=parse_id_list(os.getenv("HELPER_GUILD_IDS", ""), variable_name="HELPER_GUILD_IDS"),
            model=os.getenv("HELPER_CLAUDE_MODEL", "").strip() or DEFAULT_HELPER_MODEL,
            effort=effort,
            daily_budget_usd=daily_budget_usd,
            refresh_hours=_parse_positive_int(
                os.getenv("HELPER_REFRESH_HOURS", "6"), variable_name="HELPER_REFRESH_HOURS"
            ),
            github_token=os.getenv("GITHUB_TOKEN", "").strip() or None,
            # Optional: enables the daily English channel summaries.
            openai_api_key=os.getenv("OPENAI_NANO_API_KEY", "").strip() or None,
            data_dir=data_dir,
            status_channel_id=status_channel_id,
            overtime_url=overtime_url,
            status_interval_seconds=status_interval_seconds,
            status_panels=status_panels,
            status_extras=status_extras,
            status_timezone=parse_status_timezone(),
        )


def parse_status_settings() -> tuple[int | None, str | None, int, tuple[str, ...], tuple[str, ...]]:
    """(channel ID, server URL, interval, panels, extras) for the Overtime server panel.

    Off when HELPER_STATUS_CHANNEL_ID is unset. The URL has no default, so it lives only
    in the deployment's `.env.helper`; the channel ID and the URL must come together.
    """
    raw_channel = os.getenv("HELPER_STATUS_CHANNEL_ID", "").strip()
    url = os.getenv("HELPER_OVERTIME_URL", "").strip().rstrip("/")
    if not raw_channel and not url:
        return None, None, DEFAULT_STATUS_INTERVAL_SECONDS, STATUS_PANELS, DEFAULT_STATUS_EXTRAS
    if not raw_channel or not url:
        raise ConfigError("Set both HELPER_STATUS_CHANNEL_ID and HELPER_OVERTIME_URL, or neither.")
    if not url.startswith(("https://", "http://")):
        raise ConfigError("HELPER_OVERTIME_URL must start with https:// or http://.")
    channel_id = _parse_positive_int(raw_channel, variable_name="HELPER_STATUS_CHANNEL_ID")

    interval = _parse_positive_int(
        os.getenv("HELPER_STATUS_INTERVAL_SECONDS", str(DEFAULT_STATUS_INTERVAL_SECONDS)),
        variable_name="HELPER_STATUS_INTERVAL_SECONDS",
    )
    if interval < MIN_STATUS_INTERVAL_SECONDS:
        raise ConfigError(f"HELPER_STATUS_INTERVAL_SECONDS must be at least {MIN_STATUS_INTERVAL_SECONDS}.")

    panels = _parse_choices("HELPER_STATUS_PANELS", STATUS_PANELS, STATUS_PANELS, allow_none=False)
    extras = _parse_choices("HELPER_STATUS_EXTRAS", STATUS_EXTRAS, DEFAULT_STATUS_EXTRAS, allow_none=True)
    return channel_id, url, interval, panels, extras


def parse_status_timezone() -> str:
    """HELPER_STATUS_TIMEZONE, an IANA zone name such as Europe/Bratislava."""
    name = os.getenv("HELPER_STATUS_TIMEZONE", "").strip() or DEFAULT_STATUS_TIMEZONE
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ConfigError(f"HELPER_STATUS_TIMEZONE `{name}` is not a known time zone (e.g. Europe/Bratislava).") from exc
    return name


def _parse_choices(
    variable_name: str, choices: tuple[str, ...], default: tuple[str, ...], *, allow_none: bool
) -> tuple[str, ...]:
    """A comma list of `choices`, kept in their canonical order. Unset or empty gives `default`;
    `none` gives nothing when `allow_none`."""
    raw = os.getenv(variable_name, "").strip().lower()
    if not raw:
        return default
    if allow_none and raw == "none":
        return ()
    wanted = {part.strip() for part in raw.replace(";", ",").split(",") if part.strip()}
    if not wanted or wanted - set(choices):
        extra = " (or none)" if allow_none else ""
        raise ConfigError(f"{variable_name} takes a comma list of {', '.join(choices)}{extra}.")
    return tuple(name for name in choices if name in wanted)


def parse_id_list(raw: str, *, variable_name: str) -> frozenset[int]:
    ids: set[int] = set()
    for part in raw.replace(";", ",").split(","):
        part = part.strip()
        if not part:
            continue
        ids.add(_parse_positive_int(part, variable_name=variable_name))
    if not ids:
        raise ConfigError(f"{variable_name} must list at least one ID.")
    return frozenset(ids)
