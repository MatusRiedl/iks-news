from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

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
        )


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
