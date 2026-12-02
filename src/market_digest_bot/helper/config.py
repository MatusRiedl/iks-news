from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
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
# Social media panel: one channel message with the accounts' numbers and latest videos, plus a short
# message per new video. The title comes from .env.helper (the public repo carries no brand names).
DEFAULT_SOCIAL_TITLE = "On social"
DEFAULT_SOCIAL_INTERVAL_SECONDS = 900
MIN_SOCIAL_INTERVAL_SECONDS = 300
_YOUTUBE_CHANNEL_ID = re.compile(r"UC[\w-]{22}")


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
    # Social media panel; off while None.
    social: SocialSettings | None = None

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
            social=parse_social_settings(),
        )


@dataclass(frozen=True, slots=True)
class SocialSettings:
    channel_id: int
    title: str = DEFAULT_SOCIAL_TITLE
    interval_seconds: int = DEFAULT_SOCIAL_INTERVAL_SECONDS
    # New-video messages go here; off while None. The role, if set, is pinged in them.
    announce_channel_id: int | None = None
    announce_role_id: int | None = None
    youtube_channel_id: str | None = None
    # Without a key the YouTube row has no subscriber or view counts (the public feed has none).
    youtube_api_key: str | None = field(default=None, repr=False)  # kept out of logs and tracebacks
    # TikTok: an app's client key and secret plus the refresh token from `scripts/social_auth.py tiktok`.
    tiktok_client_key: str | None = None
    tiktok_client_secret: str | None = field(default=None, repr=False)
    tiktok_refresh_token: str | None = field(default=None, repr=False)
    # Instagram: the 60-day token from the Meta app dashboard; the bot renews it.
    instagram_token: str | None = field(default=None, repr=False)
    # X: OAuth 2.0 client ID (plus the secret for a confidential app) and the refresh token from
    # `scripts/social_auth.py x`.
    x_client_id: str | None = None
    x_client_secret: str | None = field(default=None, repr=False)
    x_refresh_token: str | None = field(default=None, repr=False)
    # Settings that were wrong or incomplete and are ignored, for the log and /helper_status.
    warnings: tuple[str, ...] = ()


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


def parse_social_settings() -> SocialSettings | None:
    """The social media panel, off when HELPER_SOCIAL_CHANNEL_ID is unset.

    Only a bad channel ID stops the bot. The owner adds the platforms' keys one at a time on the live
    box, so anything else that is wrong becomes a warning and that part stays off.
    """
    raw_channel = os.getenv("HELPER_SOCIAL_CHANNEL_ID", "").strip()
    if not raw_channel:
        return None
    channel_id = _parse_positive_int(raw_channel, variable_name="HELPER_SOCIAL_CHANNEL_ID")
    warnings: list[str] = []

    def optional_id(name: str) -> int | None:
        raw = os.getenv(name, "").strip()
        if not raw:
            return None
        if raw.isdigit() and int(raw) > 0:
            return int(raw)
        warnings.append(f"{name} is not a Discord ID; ignored")
        return None

    interval = DEFAULT_SOCIAL_INTERVAL_SECONDS
    raw_interval = os.getenv("HELPER_SOCIAL_INTERVAL_SECONDS", "").strip()
    if raw_interval:
        if raw_interval.isdigit() and int(raw_interval) >= MIN_SOCIAL_INTERVAL_SECONDS:
            interval = int(raw_interval)
        else:
            warnings.append(
                f"HELPER_SOCIAL_INTERVAL_SECONDS must be a whole number of at least {MIN_SOCIAL_INTERVAL_SECONDS}; "
                f"using {DEFAULT_SOCIAL_INTERVAL_SECONDS}"
            )

    youtube_channel_id = os.getenv("HELPER_YOUTUBE_CHANNEL_ID", "").strip() or None
    youtube_api_key = os.getenv("HELPER_YOUTUBE_API_KEY", "").strip() or None
    if youtube_channel_id and not _YOUTUBE_CHANNEL_ID.fullmatch(youtube_channel_id):
        warnings.append("HELPER_YOUTUBE_CHANNEL_ID must be a channel ID starting with UC; YouTube is off")
        youtube_channel_id = None
    if youtube_api_key and not youtube_channel_id:
        warnings.append("HELPER_YOUTUBE_API_KEY is set without a valid HELPER_YOUTUBE_CHANNEL_ID; YouTube is off")
        youtube_api_key = None

    def complete(platform: str, required: dict[str, str | None]) -> bool:
        missing = [name for name, value in required.items() if not value]
        if missing and len(missing) < len(required):
            warnings.append(f"{platform} needs {', '.join(missing)} too; {platform} is off")
        return not missing

    def env(name: str) -> str | None:
        return os.getenv(name, "").strip() or None

    tiktok = {name: env(name) for name in
              ("HELPER_TIKTOK_CLIENT_KEY", "HELPER_TIKTOK_CLIENT_SECRET", "HELPER_TIKTOK_REFRESH_TOKEN")}
    tiktok_on = complete("TikTok", tiktok)
    x = {name: env(name) for name in ("HELPER_X_CLIENT_ID", "HELPER_X_REFRESH_TOKEN")}
    x_on = complete("X", x)
    if env("HELPER_X_CLIENT_SECRET") and not x_on and not any(x.values()):
        warnings.append("X needs HELPER_X_CLIENT_ID, HELPER_X_REFRESH_TOKEN too; X is off")

    return SocialSettings(
        channel_id=channel_id,
        title=os.getenv("HELPER_SOCIAL_TITLE", "").strip()[:100] or DEFAULT_SOCIAL_TITLE,
        interval_seconds=interval,
        announce_channel_id=optional_id("HELPER_SOCIAL_ANNOUNCE_CHANNEL_ID"),
        announce_role_id=optional_id("HELPER_SOCIAL_ANNOUNCE_ROLE_ID"),
        youtube_channel_id=youtube_channel_id,
        youtube_api_key=youtube_api_key,
        tiktok_client_key=tiktok["HELPER_TIKTOK_CLIENT_KEY"] if tiktok_on else None,
        tiktok_client_secret=tiktok["HELPER_TIKTOK_CLIENT_SECRET"] if tiktok_on else None,
        tiktok_refresh_token=tiktok["HELPER_TIKTOK_REFRESH_TOKEN"] if tiktok_on else None,
        instagram_token=env("HELPER_INSTAGRAM_TOKEN"),
        x_client_id=x["HELPER_X_CLIENT_ID"] if x_on else None,
        x_client_secret=env("HELPER_X_CLIENT_SECRET") if x_on else None,
        x_refresh_token=x["HELPER_X_REFRESH_TOKEN"] if x_on else None,
        warnings=tuple(warnings),
    )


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
