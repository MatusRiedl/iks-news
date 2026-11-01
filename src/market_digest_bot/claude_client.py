"""Shared Claude client for the analysis tasks (digest curation, portfolio review).

`claude_json` returns the model's JSON text. Callers parse and validate it the
same way they handle the OpenAI/Gemini answers, so a bad Claude reply falls
through to the next provider like any other failure.
"""

from __future__ import annotations

import logging
from typing import Any

from anthropic import AsyncAnthropic

from .config import DEFAULT_CLAUDE_EFFORT, DEFAULT_CLAUDE_MODEL, model_env

LOGGER = logging.getLogger("market_digest_bot")

CLAUDE_MODEL = model_env("CLAUDE_MODEL", DEFAULT_CLAUDE_MODEL)
_VALID_EFFORTS = ("low", "medium", "high", "xhigh", "max")
# On a safety-classifier decline the API re-runs the request on Anthropic's
# recommended fallback model inside the same call instead of returning a refusal.
FALLBACK_BETA = "server-side-fallback-2026-07-01"
# List prices per million tokens: input, output, cache read, 5-minute cache
# write (1.25x input). Used for the logged estimates and the helper's daily
# budget. Unknown models are priced as Opus, so an estimate never runs low.
_PRICES = {
    "claude-opus-5-5": (4.0, 20.0, 0.20, 5.0),
    "claude-sonnet-5-5": (2.0, 10.0, 0.20, 2.5),
}
# Structured outputs reject these JSON-schema keywords. The callers' validators
# already enforce counts and ranges in code, so they are dropped before sending.
_UNSUPPORTED_SCHEMA_KEYS = frozenset(
    ("minItems", "maxItems", "minimum", "maximum", "minLength", "maxLength")
)
# xhigh effort on a long prompt can think for several minutes.
_TIMEOUT_SECONDS = 600.0

_api_key: str | None = None
_client: AsyncAnthropic | None = None


class ClaudeResponseError(RuntimeError):
    """Raised when Claude returns no usable answer (refusal, truncation, empty text)."""


def _resolve_effort(raw: str) -> str:
    effort = raw.strip().lower()
    if effort in _VALID_EFFORTS:
        return effort
    LOGGER.warning("Ignoring invalid CLAUDE_EFFORT=%r; using %s.", raw, DEFAULT_CLAUDE_EFFORT)
    return DEFAULT_CLAUDE_EFFORT


CLAUDE_EFFORT = _resolve_effort(model_env("CLAUDE_EFFORT", DEFAULT_CLAUDE_EFFORT))


def configure(*, api_key: str | None) -> None:
    global _api_key, _client
    _api_key = (api_key or "").strip() or None
    _client = None


def is_configured() -> bool:
    return _api_key is not None


def describe() -> str:
    return f"Claude ({CLAUDE_MODEL}, effort {CLAUDE_EFFORT})"


def _get_client() -> AsyncAnthropic:
    global _client
    if _api_key is None:
        raise RuntimeError("ANTHROPIC_API_KEY is not configured.")
    if _client is None:
        _client = AsyncAnthropic(api_key=_api_key, timeout=_TIMEOUT_SECONDS, max_retries=2)
    return _client


def get_client() -> AsyncAnthropic:
    """The shared client, for callers that build their own requests (the helper's tool loop)."""
    return _get_client()


def strip_unsupported_schema(schema: Any) -> Any:
    if isinstance(schema, dict):
        return {
            key: strip_unsupported_schema(value)
            for key, value in schema.items()
            if key not in _UNSUPPORTED_SCHEMA_KEYS
        }
    if isinstance(schema, list):
        return [strip_unsupported_schema(value) for value in schema]
    return schema


def estimate_cost_usd(usage: Any, model: str | None = None) -> float:
    """Estimated cost of one response. Pass `response.model`, the model that served it."""
    price_input, price_output, price_cache_read, price_cache_write = _PRICES.get(
        model or CLAUDE_MODEL, _PRICES["claude-opus-5-5"]
    )
    input_tokens = getattr(usage, "input_tokens", 0) or 0
    output_tokens = getattr(usage, "output_tokens", 0) or 0
    cache_read = getattr(usage, "cache_read_input_tokens", 0) or 0
    cache_write = getattr(usage, "cache_creation_input_tokens", 0) or 0
    return (
        input_tokens * price_input
        + output_tokens * price_output
        + cache_read * price_cache_read
        + cache_write * price_cache_write
    ) / 1_000_000


async def claude_json(
    *,
    system: str,
    prompt: str,
    schema: dict[str, Any],
    label: str,
    effort: str | None = None,
    max_tokens: int = 64_000,
) -> str:
    """Run one structured-output request and return the JSON text."""
    client = _get_client()
    async with client.beta.messages.stream(
        model=CLAUDE_MODEL,
        max_tokens=max_tokens,
        system=system,
        messages=[{"role": "user", "content": prompt}],
        output_config={
            "effort": effort or CLAUDE_EFFORT,
            "format": {"type": "json_schema", "schema": strip_unsupported_schema(schema)},
        },
        fallbacks="default",
        betas=[FALLBACK_BETA],
    ) as stream:
        message = await stream.get_final_message()

    usage = message.usage
    LOGGER.info(
        "Claude %s: model=%s stop=%s in=%s out=%s cache_read=%s est=$%.4f",
        label,
        message.model,
        message.stop_reason,
        getattr(usage, "input_tokens", None),
        getattr(usage, "output_tokens", None),
        getattr(usage, "cache_read_input_tokens", None),
        estimate_cost_usd(usage, message.model),
    )

    if message.stop_reason == "refusal":
        details = getattr(message, "stop_details", None)
        raise ClaudeResponseError(f"Claude declined the {label} request ({details}).")
    if message.stop_reason == "max_tokens":
        raise ClaudeResponseError(f"Claude hit max_tokens={max_tokens} on the {label} request.")

    text = "".join(block.text for block in message.content if block.type == "text").strip()
    if not text:
        raise ClaudeResponseError(f"Claude returned no text for the {label} request.")
    return text
