from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import load_dotenv

FIXED_NEWS_TIMEZONE = "Europe/Budapest"
# Primary model for every OpenAI-backed task; OPENAI_MODEL in the env overrides it.
DEFAULT_OPENAI_MODEL = "gpt-6-luna"
# Digest curation and the standing portfolio run on Claude first; CLAUDE_MODEL
# and CLAUDE_EFFORT in the env override these.
DEFAULT_CLAUDE_MODEL = "claude-opus-5-5"
DEFAULT_CLAUDE_EFFORT = "xhigh"


class ConfigError(RuntimeError):
    """Raised when required configuration is missing or invalid."""


@dataclass(slots=True)
class AppConfig:
    discord_token: str
    default_timezone: str
    default_post_time: str
    default_language: str
    data_dir: Path
    test_guild_id: int | None
    ollama_base_url: str | None
    ollama_model: str | None
    ollama_timeout_seconds: int
    ollama_keep_alive: str
    ollama_num_ctx: int
    gemini_api_key: str | None
    groq_api_key: str | None
    openai_nano_api_key: str | None
    openai_mini_api_key: str | None
    openrouter_api_key: str | None
    anthropic_api_key: str | None
    f1_enabled_global: bool

    @classmethod
    def from_env(cls) -> "AppConfig":
        load_dotenv()

        discord_token = os.getenv("DISCORD_TOKEN", "").strip()
        default_timezone = FIXED_NEWS_TIMEZONE
        default_post_time = os.getenv("DEFAULT_POST_TIME", "08:30").strip()
        default_language = normalize_language(os.getenv("DEFAULT_LANGUAGE", "sk"), variable_name="DEFAULT_LANGUAGE")
        data_dir = Path(os.getenv("DATA_DIR", "data")).expanduser()
        test_guild_raw = os.getenv("DISCORD_TEST_GUILD_ID", "").strip()
        ollama_base_url = _get_optional_env("OLLAMA_BASE_URL", default="http://localhost:11434")
        ollama_model = _get_optional_env("OLLAMA_MODEL", default="gemma4:26b")
        ollama_timeout_seconds = _parse_positive_int(
            os.getenv("OLLAMA_TIMEOUT_SECONDS", "180"),
            variable_name="OLLAMA_TIMEOUT_SECONDS",
        )
        ollama_keep_alive = (os.getenv("OLLAMA_KEEP_ALIVE", "10m") or "").strip() or "10m"
        ollama_num_ctx = _parse_positive_int(
            os.getenv("OLLAMA_NUM_CTX", "8192"),
            variable_name="OLLAMA_NUM_CTX",
        )
        gemini_api_key = os.getenv("GEMINI_API_KEY", "").strip() or None
        groq_api_key = os.getenv("GROQ_API_KEY", "").strip() or None
        openai_nano_api_key = os.getenv("OPENAI_NANO_API_KEY", "").strip() or None
        openai_mini_api_key = os.getenv("OPENAI_MINI_API_KEY", "").strip() or None
        openrouter_api_key = os.getenv("OPENROUTER_API_KEY", "").strip() or None
        anthropic_api_key = os.getenv("ANTHROPIC_API_KEY", "").strip() or None
        f1_flag_raw = os.getenv("F1_ENABLED_GLOBAL", "true").strip().lower()
        f1_enabled_global = f1_flag_raw not in {"0", "false", "no", "off"}

        if not ollama_base_url or not ollama_model:
            ollama_base_url = None
            ollama_model = None

        missing = [
            name
            for name, value in (
                ("DISCORD_TOKEN", discord_token),
            )
            if not value
        ]
        if missing:
            joined = ", ".join(missing)
            raise ConfigError(f"Missing required environment variables: {joined}")

        _validate_time_24h(default_post_time)

        try:
            ZoneInfo(default_timezone)
        except ZoneInfoNotFoundError as exc:
            raise ConfigError(
                f"The fixed bot timezone `{default_timezone}` is not available on this system."
            ) from exc

        test_guild_id: int | None = None
        if test_guild_raw:
            try:
                test_guild_id = int(test_guild_raw)
            except ValueError as exc:
                raise ConfigError("DISCORD_TEST_GUILD_ID must be an integer.") from exc

        data_dir.mkdir(parents=True, exist_ok=True)

        return cls(
            discord_token=discord_token,
            default_timezone=default_timezone,
            default_post_time=default_post_time,
            default_language=default_language,
            data_dir=data_dir,
            test_guild_id=test_guild_id,
            ollama_base_url=ollama_base_url,
            ollama_model=ollama_model,
            ollama_timeout_seconds=ollama_timeout_seconds,
            ollama_keep_alive=ollama_keep_alive,
            ollama_num_ctx=ollama_num_ctx,
            gemini_api_key=gemini_api_key,
            groq_api_key=groq_api_key,
            openai_nano_api_key=openai_nano_api_key,
            openai_mini_api_key=openai_mini_api_key,
            openrouter_api_key=openrouter_api_key,
            anthropic_api_key=anthropic_api_key,
            f1_enabled_global=f1_enabled_global,
        )


def _validate_time_24h(value: str) -> None:
    parts = value.split(":")
    if len(parts) != 2:
        raise ConfigError("DEFAULT_POST_TIME must use HH:MM 24-hour format, for example 08:30.")

    try:
        hour = int(parts[0])
        minute = int(parts[1])
    except ValueError as exc:
        raise ConfigError("DEFAULT_POST_TIME must use HH:MM 24-hour format, for example 08:30.") from exc

    if not 0 <= hour <= 23 or not 0 <= minute <= 59:
        raise ConfigError("DEFAULT_POST_TIME must be a valid 24-hour time, for example 08:30 or 17:45.")


def normalize_language(value: str, *, variable_name: str = "language") -> str:
    language = value.strip().lower()
    if language not in {"en", "sk"}:
        raise ConfigError(f"{variable_name} must be either `en` or `sk`.")
    return language


def model_env(name: str, default: str) -> str:
    """Read a model-ID override from the environment, falling back to *default*.

    Modules resolve their model constants at import time, which happens before
    `AppConfig.from_env()` runs. Without loading dotenv here, a `.env` override
    would be silently ignored on local runs while working in Docker (where
    compose injects env_file values into the real process environment).
    """
    load_dotenv()
    return (os.getenv(name) or "").strip() or default


def _get_optional_env(name: str, *, default: str | None = None) -> str | None:
    raw_value = os.getenv(name)
    if raw_value is None:
        return default

    value = raw_value.strip()
    return value or None


def _parse_positive_int(value: str, *, variable_name: str) -> int:
    try:
        parsed = int(value.strip())
    except ValueError as exc:
        raise ConfigError(f"{variable_name} must be a positive integer.") from exc

    if parsed <= 0:
        raise ConfigError(f"{variable_name} must be a positive integer.")
    return parsed
