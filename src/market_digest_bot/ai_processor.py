from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time as _time
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

import httpx

from . import claude_client
from .config import DEFAULT_OPENAI_MODEL, model_env
from .models import NewsItem

if TYPE_CHECKING:  # news_fetcher imports this module, so import only for type hints
    from .news_fetcher import NewsBundle

try:
    from google import genai
except ImportError:  # pragma: no cover - optional until dependency is installed
    genai = None

LOGGER = logging.getLogger("market_digest_bot")
GEMINI_MODEL_NAME = model_env("GEMINI_MODEL", "gemini-2.5-flash")
GROQ_MODEL_NAME = model_env("GROQ_MODEL", "openai/gpt-oss-120b")
GROQ_API_URL = "https://api.groq.com/openai/v1/chat/completions"
# Single primary model for every OpenAI-backed task. The nano name is kept only
# so existing .env files and deploy.sh keep working unchanged.
OPENAI_MODEL = model_env("OPENAI_MODEL", DEFAULT_OPENAI_MODEL)
OPENAI_NANO_MODEL = OPENAI_MODEL
# Digest ranking + overview forms an economic view, so the OpenAI fallback
# thinks before answering. Everything else is extraction or short rewriting and
# runs with reasoning off.
OPENAI_ANALYSIS_REASONING_EFFORT = "high"
_OPENAI_MAX_COMPLETION_TOKENS = 4096
# Reasoning tokens count against max_completion_tokens, so a reasoning call at
# the plain budget can spend it all thinking and return an empty body.
_OPENAI_REASONING_MAX_COMPLETION_TOKENS = 25_000
_OPENAI_TIMEOUT_SECONDS = 60.0
_OPENAI_REASONING_TIMEOUT_SECONDS = 180.0
OPENAI_API_URL = "https://api.openai.com/v1/chat/completions"
OPENROUTER_API_URL = "https://openrouter.ai/api/v1/chat/completions"
OPENROUTER_GEMMA_MODEL = "google/gemma-4-31b-it:free"
MAX_ITEMS = {
    "macro": 4,
    "stock": 4,
    "crypto": 3,
}

_ROOT_KEYS = ("overview", "macro_summary", "macro", "stock", "crypto")
_TRANSLATION_ROOT_KEYS = ("translations",)
_JSON_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*(.*?)\s*```\s*$", re.IGNORECASE | re.DOTALL)
# Both guilds post in Slovak at the same slots, so the second run usually sees
# the same candidates and can reuse the first run's (Claude xhigh) curation.
_CURATION_CACHE_TTL_SECONDS = 3600.0
_curation_cache: dict[str, tuple[float, "AiResult"]] = {}

_ollama_settings: "OllamaSettings" | None = None
_gemini_client: Any | None = None
_groq_api_key: str | None = None
_openai_nano_api_key: str | None = None
_openrouter_api_key: str | None = None


@dataclass(slots=True)
class AiResult:
    overview: str
    macro_news: list[NewsItem]
    stock_news: list[NewsItem]
    crypto_news: list[NewsItem]
    macro_summary: str = ""


@dataclass(slots=True)
class OllamaSettings:
    base_url: str
    model: str
    timeout_seconds: float
    keep_alive: str
    num_ctx: int


def configure(
    *,
    ollama_base_url: str | None = None,
    ollama_model: str | None = None,
    ollama_timeout_seconds: float = 180.0,
    ollama_keep_alive: str = "10m",
    ollama_num_ctx: int = 8192,
    gemini_api_key: str | None = None,
    groq_api_key: str | None = None,
    openai_nano_api_key: str | None = None,
    openrouter_api_key: str | None = None,
    anthropic_api_key: str | None = None,
) -> None:
    global _ollama_settings, _gemini_client, _groq_api_key, _openai_nano_api_key, _openrouter_api_key

    ollama_url = (ollama_base_url or "").strip().rstrip("/")
    ollama_model_name = (ollama_model or "").strip()
    if ollama_url and ollama_model_name:
        _ollama_settings = OllamaSettings(
            base_url=ollama_url,
            model=ollama_model_name,
            timeout_seconds=float(ollama_timeout_seconds),
            keep_alive=(ollama_keep_alive or "10m").strip() or "10m",
            num_ctx=ollama_num_ctx,
        )
    else:
        _ollama_settings = None

    gemini_key = (gemini_api_key or "").strip()
    _groq_api_key = (groq_api_key or "").strip() or None
    _openai_nano_api_key = (openai_nano_api_key or "").strip() or None
    _openrouter_api_key = (openrouter_api_key or "").strip() or None
    claude_client.configure(api_key=anthropic_api_key)
    _curation_cache.clear()

    if not gemini_key or genai is None:
        _gemini_client = None
        if gemini_key and genai is None:
            LOGGER.warning("Gemini API key was provided, but google-genai is not installed.")
    else:
        _gemini_client = genai.Client(api_key=gemini_key)


def describe_provider_chain() -> str:
    """Describe the digest-curation chain (headline translation skips Claude)."""
    providers: list[str] = []
    if claude_client.is_configured():
        providers.append(claude_client.describe())
    if _openai_nano_api_key:
        providers.append(f"OpenAI-Nano ({OPENAI_NANO_MODEL})")
    if _openrouter_api_key:
        providers.append(f"OpenRouter ({OPENROUTER_GEMMA_MODEL})")
    if _ollama_settings is not None:
        providers.append(f"Ollama ({_ollama_settings.model})")
    if _gemini_client is not None:
        providers.append(f"Gemini ({GEMINI_MODEL_NAME})")
    if _groq_api_key:
        providers.append(f"Groq ({GROQ_MODEL_NAME})")

    if not providers:
        return "local non-AI fallback only"
    return " -> ".join([*providers, "local non-AI fallback"])


async def process_bundle(
    bundle: "NewsBundle",
    language: str,
    *,
    target_date: date | None = None,
) -> AiResult | None:
    if not any((bundle.macro_news, bundle.stock_news, bundle.crypto_news)):
        return None

    prompt = _build_prompt(bundle, language=language, target_date=target_date)
    response_schema = _build_response_schema(bundle)
    # The prompt's reference timestamp differs by a minute between guilds, so
    # the key covers only the date, language and candidate list.
    cache_key = _curation_cache_key(bundle, language=language, target_date=target_date)
    cached = _get_cached_curation(cache_key)
    if cached is not None:
        LOGGER.info("Digest curation reused a cached result from the last hour.")
        return cached

    for provider_name, response_loader in _build_provider_loaders(
        claude_loader=lambda: _generate_claude_digest_response(prompt, response_schema),
        openai_nano_loader=lambda: _generate_openai_nano_digest_response(prompt, response_schema),
        openrouter_loader=lambda: _generate_openrouter_digest_response(prompt),
        ollama_loader=lambda: _generate_ollama_digest_response(prompt),
        gemini_loader=lambda: asyncio.to_thread(_generate_gemini_response, prompt, response_schema),
        groq_loader=lambda: _generate_groq_response(prompt, response_schema),
    ):
        result = await _process_with_provider(
            provider_name=provider_name,
            response_loader=response_loader,
            bundle=bundle,
        )
        if result is not None:
            LOGGER.info("Digest curation used %s.", provider_name)
            _curation_cache[cache_key] = (_time.monotonic(), _copy_ai_result(result))
            return result

    LOGGER.info("Digest curation used the local non-AI fallback.")
    return None


async def translate_headlines(items: list[NewsItem], *, language: str) -> list[NewsItem]:
    copied_items = [replace(item) for item in items]
    if not copied_items or language != "sk":
        return copied_items

    prompt = _build_translation_prompt(copied_items, language=language)
    response_schema = _build_translation_response_schema(candidate_count=len(copied_items))

    for provider_name, response_loader in _build_provider_loaders(
        openai_nano_loader=lambda: _generate_openai_nano_translation_response(prompt, response_schema),
        openrouter_loader=lambda: _generate_openrouter_translation_response(prompt),
        ollama_loader=lambda: _generate_ollama_translation_response(prompt),
        gemini_loader=lambda: asyncio.to_thread(_generate_gemini_response, prompt, response_schema),
        groq_loader=lambda: _generate_groq_translation_response(prompt, response_schema),
    ):
        result = await _translate_headlines_with_provider(
            provider_name=provider_name,
            response_loader=response_loader,
            items=copied_items,
        )
        if result is not None:
            LOGGER.info("Fallback headline translation used %s.", provider_name)
            return result

    LOGGER.info("Fallback headline translation kept the original selected headlines.")
    return copied_items


def _curation_cache_key(bundle: "NewsBundle", *, language: str, target_date: date | None) -> str:
    candidates = _build_prompt(bundle, language=language, target_date=None)
    raw = f"{language}|{target_date.isoformat() if target_date else ''}|{candidates}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _get_cached_curation(cache_key: str) -> AiResult | None:
    now = _time.monotonic()
    for key, (stored_at, _result) in list(_curation_cache.items()):
        if now - stored_at > _CURATION_CACHE_TTL_SECONDS:
            del _curation_cache[key]
    entry = _curation_cache.get(cache_key)
    return _copy_ai_result(entry[1]) if entry is not None else None


def _copy_ai_result(result: AiResult) -> AiResult:
    return AiResult(
        overview=result.overview,
        macro_news=[replace(item) for item in result.macro_news],
        stock_news=[replace(item) for item in result.stock_news],
        crypto_news=[replace(item) for item in result.crypto_news],
        macro_summary=result.macro_summary,
    )


def _build_provider_loaders(
    *,
    claude_loader: Any | None = None,
    openai_nano_loader: Any | None = None,
    openrouter_loader: Any | None = None,
    ollama_loader: Any | None = None,
    gemini_loader: Any | None = None,
    groq_loader: Any | None = None,
) -> list[tuple[str, Any]]:
    loaders: list[tuple[str, Any]] = []
    if claude_client.is_configured() and claude_loader is not None:
        loaders.append(("Claude", claude_loader))
    if _openai_nano_api_key and openai_nano_loader is not None:
        loaders.append(("OpenAI-Nano", openai_nano_loader))
    if _openrouter_api_key and openrouter_loader is not None:
        loaders.append(("OpenRouter", openrouter_loader))
    if _ollama_settings is not None and ollama_loader is not None:
        loaders.append(("Ollama", ollama_loader))
    if _gemini_client is not None and gemini_loader is not None:
        loaders.append(("Gemini", gemini_loader))
    if _groq_api_key and groq_loader is not None:
        loaders.append(("Groq", groq_loader))
    return loaders


async def _process_with_provider(
    *,
    provider_name: str,
    response_loader: Any,
    bundle: "NewsBundle",
) -> AiResult | None:
    try:
        response_text = await response_loader()
        payload = _normalize_payload(_load_json_response(response_text))
        overview, macro_summary, selections = _validate_payload(payload, bundle=bundle)
    except json.JSONDecodeError as exc:
        LOGGER.warning("%s response was not valid JSON: %s", provider_name, exc)
        return None
    except ValueError as exc:
        LOGGER.warning("%s response validation failed: %s", provider_name, exc)
        return None
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("%s processing failed: %s", provider_name, exc)
        return None

    return AiResult(
        overview=overview,
        macro_news=_copy_selected_items(bundle.macro_news, selections["macro"]),
        stock_news=_copy_selected_items(bundle.stock_news, selections["stock"]),
        crypto_news=_copy_selected_items(bundle.crypto_news, selections["crypto"]),
        macro_summary=macro_summary,
    )


async def _translate_headlines_with_provider(
    *,
    provider_name: str,
    response_loader: Any,
    items: list[NewsItem],
) -> list[NewsItem] | None:
    try:
        response_text = await response_loader()
        payload = _load_json_response(response_text)
        return _validate_translation_payload(payload, items=items)
    except json.JSONDecodeError as exc:
        LOGGER.warning("%s headline translation response was not valid JSON: %s", provider_name, exc)
        return None
    except ValueError as exc:
        LOGGER.warning("%s headline translation validation failed: %s", provider_name, exc)
        return None
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("%s headline translation failed: %s", provider_name, exc)
        return None


def _generate_gemini_response(prompt: str, response_schema: dict[str, Any]) -> str:
    if _gemini_client is None:
        raise RuntimeError("Gemini client is not configured.")

    response = _gemini_client.models.generate_content(
        model=GEMINI_MODEL_NAME,
        contents=prompt,
        config={
            "temperature": 0.0,
            "response_mime_type": "application/json",
            "response_json_schema": response_schema,
        },
    )

    text = getattr(response, "text", None)
    if not text:
        raise ValueError("Gemini returned an empty response body.")
    return text


async def _generate_ollama_digest_response(prompt: str) -> str:
    return await _generate_ollama_response(
        system_prompt="You are a precise financial news editor. Return a valid JSON object only, with no prose or markdown.",
        user_content=(
            f"{prompt}\n\n"
            "Return a JSON object with exactly these top-level keys: "
            f"{', '.join(_ROOT_KEYS)}.\n\n"
            f"{_build_ollama_digest_contract()}"
        ),
    )


async def _generate_ollama_translation_response(prompt: str) -> str:
    return await _generate_ollama_response(
        system_prompt=(
            "You are a precise financial headline translator. "
            "Return a valid JSON object only, with no prose or markdown."
        ),
        user_content=(
            f"{prompt}\n\n"
            "Return a JSON object with exactly this top-level key: "
            f"{', '.join(_TRANSLATION_ROOT_KEYS)}.\n\n"
            f"{_build_ollama_translation_contract()}"
        ),
    )


async def _generate_ollama_response(*, system_prompt: str, user_content: str) -> str:
    if _ollama_settings is None:
        raise RuntimeError("Ollama is not configured.")

    request_json = {
        "model": _ollama_settings.model,
        "stream": False,
        "format": "json",
        "keep_alive": _ollama_settings.keep_alive,
        "options": {
            "temperature": 0,
            "num_ctx": _ollama_settings.num_ctx,
        },
        "messages": [
            {
                "role": "system",
                "content": system_prompt,
            },
            {
                "role": "user",
                "content": user_content,
            },
        ],
    }

    async with httpx.AsyncClient(timeout=_ollama_settings.timeout_seconds) as client:
        response = await client.post(
            f"{_ollama_settings.base_url}/api/chat",
            headers={"Content-Type": "application/json"},
            json=request_json,
        )
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            detail = exc.response.text.strip()
            if detail:
                raise RuntimeError(f"Ollama request failed: {detail}") from exc
            raise

    return _extract_ollama_response_text(response.json())


async def _groq_request(
    *, system_prompt: str, user_content: str, response_schema: dict[str, Any], error_label: str
) -> str:
    """Shared Groq call. Strict schema mode removes the ambiguity that let the
    model invent its own field names for array items (e.g. {"headline": ...}
    instead of {"index": N}), which validation then rejected."""
    if not _groq_api_key:
        raise RuntimeError("Groq API key is not configured.")

    request_json = {
        "model": GROQ_MODEL_NAME,
        "temperature": 0,
        "include_reasoning": False,
        "reasoning_effort": "low",
        "max_completion_tokens": 4096,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content},
        ],
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": error_label, "strict": True, "schema": response_schema},
        },
    }

    async with httpx.AsyncClient(timeout=30.0) as client:
        response = await client.post(
            GROQ_API_URL,
            headers={
                "Authorization": f"Bearer {_groq_api_key}",
                "Content-Type": "application/json",
            },
            json=request_json,
        )
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            detail = exc.response.text.strip()
            if detail:
                raise RuntimeError(f"Groq {error_label} request failed: {detail}") from exc
            raise

    return _extract_openai_compat_response_text(response.json())


async def _generate_groq_response(prompt: str, response_schema: dict[str, Any]) -> str:
    return await _groq_request(
        system_prompt="You are a precise financial news editor. Return a valid JSON object only, with no prose or markdown.",
        user_content=(
            f"{prompt}\n\n"
            "Return a JSON object with exactly these top-level keys: "
            f"{', '.join(_ROOT_KEYS)}."
        ),
        response_schema=response_schema,
        error_label="digest",
    )


async def _generate_groq_translation_response(prompt: str, response_schema: dict[str, Any]) -> str:
    return await _groq_request(
        system_prompt="You are a precise financial headline translator. Return a valid JSON object only, with no prose or markdown.",
        user_content=(
            f"{prompt}\n\n"
            "Return a JSON object with exactly this top-level key: "
            f"{', '.join(_TRANSLATION_ROOT_KEYS)}."
        ),
        response_schema=response_schema,
        error_label="headline translation",
    )


def _build_prompt(bundle: "NewsBundle", *, language: str, target_date: date | None = None) -> str:
    output_language = "Slovak" if language == "sk" else "English"
    context_lines = _build_time_context_lines(target_date)

    return "\n".join(
        [
            "You are curating a concise financial market digest.",
            f"Write the overview and macro_summary in {output_language}.",
            *context_lines,
            "Tasks:",
            "1. Deduplicate semantically within and across categories: each story appears at most once in the whole digest.",
            "2. Keep only hard-news items with concrete market relevance.",
            "3. In `macro`, keep macroeconomics, rates, commodities, geopolitics, and broad market-wide developments.",
            "4. In `stock`, keep company-specific or sector equity stories such as earnings, guidance, lawsuits, analyst actions, plant shutdowns, production changes, mergers, and other material business updates.",
            "5. Prioritize fresh, high-impact developments from today, especially breaking news that moved markets or changed the outlook.",
            "6. Exclude personal-finance advice, tax tips, listicles, watch-live teasers, TV segment plugs, trading setups, generic biggest-movers roundups, and shopping-style analyst recommendations unless they report a clear market-moving event.",
            "7. Do not place broad index, oil, rate, or geopolitics headlines in `stock` unless the story is centered on a named company event.",
            "8. Rank the remaining items by market significance first and freshness second, not click appeal.",
            "9. Return at most 4 macro items, 4 stock items, and 3 crypto items.",
            "10. Write a 1-2 sentence overview (at most 40 words) of the overall market direction and its main driver. Do not list individual company stories; their headlines are shown below it. Mention crypto only if it is clearly part of the broader market story.",
            "11. Write a 1-2 sentence macro_summary (at most 40 words) of the macro picture from the selected macro items: rates, inflation, commodities, geopolitics. Do not repeat the overview.",
            "Rules:",
            "- Use only the provided 0-based indices.",
            "- Preserve category boundaries; do not move an item to another category.",
            "- Keep selected headlines in their original feed language. Do not translate titles.",
            "- If a category has nothing worth keeping, return an empty list.",
            "- Return JSON only.",
            f"- Valid macro indices: {_format_index_range(bundle.macro_news)}.",
            f"- Valid stock indices: {_format_index_range(bundle.stock_news)}.",
            f"- Valid crypto indices: {_format_index_range(bundle.crypto_news)}.",
            "",
            "Macro candidates:",
            _format_category_items(bundle.macro_news),
            "",
            "Stock candidates:",
            _format_category_items(bundle.stock_news),
            "",
            "Crypto candidates:",
            _format_category_items(bundle.crypto_news),
        ]
    )


def _build_translation_prompt(items: list[NewsItem], *, language: str) -> str:
    output_language = "Slovak" if language == "sk" else "English"

    return "\n".join(
        [
            "Translate each financial news headline into natural, concise Slovak.",
            f"Write all translated headlines in {output_language}.",
            "Rules:",
            "- Return every provided index exactly once.",
            "- Preserve company names, ticker symbols, quoted phrases, and numbers.",
            "- Do not summarize, shorten, censor, or explain the headline.",
            "- If a headline is already in Slovak, keep it in natural Slovak.",
            "- Prefer standard Slovak financial terminology when applicable.",
            "- Return JSON only.",
            "",
            "Preferred terminology:",
            "- rate cut -> zníženie sadzieb",
            "- rate hike -> zvýšenie sadzieb",
            "- yield -> výnos",
            "- bond yield -> výnos dlhopisov",
            "- treasury -> štátny dlhopis USA",
            "- guidance -> výhľad",
            "- outlook -> výhľad",
            "- earnings -> výsledky",
            "- revenue -> tržby",
            "- profit -> zisk",
            "- shares -> akcie",
            "- merger -> fúzia",
            "- acquisition -> akvizícia",
            "- layoffs -> prepúšťanie",
            "- inflation -> inflácia",
            "",
            "Headlines:",
            "\n".join(f"{index}. {item.title}" for index, item in enumerate(items)),
        ]
    )

def _format_category_items(items: list[NewsItem]) -> str:
    if not items:
        return "(none)"

    return "\n".join(
        f"{index}. [{item.source}] {item.title}{_format_summary_suffix(item.summary)}"
        for index, item in enumerate(items)
    )


def _format_summary_suffix(summary: str) -> str:
    cleaned = summary.strip()
    if not cleaned:
        return ""
    compact = cleaned.replace("\n", " ")
    if len(compact) > 180:
        compact = compact[:177].rstrip() + "..."
    return f" | Summary: {compact}"


def _format_index_range(items: list[NewsItem]) -> str:
    if not items:
        return "none available"
    return f"0 to {len(items) - 1}"


def _build_time_context_lines(target_date: date | None) -> list[str]:
    if target_date is None:
        return []

    reference_utc = datetime.now(UTC)
    eastern_now = reference_utc.astimezone(ZoneInfo("America/New_York"))
    return [
        f"Digest target date: {target_date.isoformat()}.",
        f"Reference timestamp: {reference_utc.strftime('%Y-%m-%d %H:%M UTC')} / {eastern_now.strftime('%Y-%m-%d %H:%M ET')}.",
        f"US market session context: {_describe_us_market_session(eastern_now)}.",
    ]


def _describe_us_market_session(eastern_now: datetime) -> str:
    if eastern_now.weekday() >= 5:
        return "weekend or holiday-style closed-market context"

    current_time = eastern_now.timetz().replace(tzinfo=None)
    if current_time < time(9, 30):
        return "premarket"
    if current_time < time(16, 0):
        return "regular trading hours"
    return "after-hours"


def _load_json_response(response_text: str) -> Any:
    return json.loads(_normalize_json_text(response_text))


def _normalize_json_text(response_text: str) -> str:
    cleaned = response_text.strip()
    if not cleaned:
        return cleaned

    fence_match = _JSON_FENCE_RE.match(cleaned)
    if fence_match:
        return fence_match.group(1).strip()
    return cleaned


def _build_ollama_digest_contract() -> str:
    item_shape = '{"index": 0}'
    item_rule = (
        "Every object inside macro, stock, and crypto must contain the integer key index, "
        "and index must be the only key."
    )
    return "\n".join(
        [
            "JSON contract:",
            "{",
            '  "overview": "<non-empty string>",',
            '  "macro_summary": "<string>",',
            f'  "macro": [{item_shape}],',
            f'  "stock": [{item_shape}],',
            f'  "crypto": [{item_shape}]',
            "}",
            "Use empty arrays for categories with no valid selections.",
            "Do not return an empty object.",
            "Do not return empty objects inside macro, stock, or crypto.",
            item_rule,
            "Do not include any keys other than overview, macro_summary, macro, stock, and crypto.",
        ]
    )


def _build_ollama_translation_contract() -> str:
    return "\n".join(
        [
            "JSON contract:",
            '{',
            '  "translations": [',
            '    {"index": 0, "title_translated": "<non-empty Slovak string>"}',
            "  ]",
            "}",
            "Return one translation object for every input headline.",
            "Each translation object must contain an integer index and a non-empty title_translated string.",
            "Do not include any keys other than translations.",
        ]
    )


def _build_translation_response_schema(*, candidate_count: int) -> dict[str, Any]:
    enum_values = [0] if candidate_count <= 0 else list(range(candidate_count))
    return {
        "type": "object",
        "properties": {
            "translations": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "index": {
                            "type": "integer",
                            "enum": enum_values,
                            "description": "0-based index into the original headline list.",
                        },
                        "title_translated": {
                            "type": "string",
                            "description": "Natural Slovak translation of the headline.",
                        },
                    },
                    "required": ["index", "title_translated"],
                    "additionalProperties": False,
                },
                "minItems": candidate_count,
                "maxItems": candidate_count,
            },
        },
        "required": list(_TRANSLATION_ROOT_KEYS),
        "additionalProperties": False,
    }


def _normalize_payload(payload: Any) -> Any:
    if not isinstance(payload, dict):
        return payload

    normalized: dict[str, Any] = {key: payload.get(key) for key in _ROOT_KEYS}
    allowed_item_keys = {"index"}

    for category in ("macro", "stock", "crypto"):
        raw_items = normalized.get(category)
        if not isinstance(raw_items, list):
            continue

        cleaned_items: list[Any] = []
        for raw in raw_items:
            if not isinstance(raw, dict):
                cleaned_items.append(raw)
                continue
            cleaned_items.append({key: raw.get(key) for key in allowed_item_keys if key in raw})
        normalized[category] = cleaned_items

    return normalized


def _build_response_schema(bundle: "NewsBundle") -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "overview": {
                "type": "string",
                "description": "A 1-2 sentence market overview in the requested language.",
            },
            "macro_summary": {
                "type": "string",
                "description": "A 1-2 sentence macro summary in the requested language.",
            },
            "macro": _build_category_schema(
                max_items=MAX_ITEMS["macro"],
                candidate_count=len(bundle.macro_news),
                description="Selected macro/economics hard-news items in ranked order.",
            ),
            "stock": _build_category_schema(
                max_items=MAX_ITEMS["stock"],
                candidate_count=len(bundle.stock_news),
                description="Selected stock-market hard-news items in ranked order.",
            ),
            "crypto": _build_category_schema(
                max_items=MAX_ITEMS["crypto"],
                candidate_count=len(bundle.crypto_news),
                description="Selected crypto hard-news items in ranked order.",
            ),
        },
        "required": list(_ROOT_KEYS),
        "additionalProperties": False,
    }


def _build_category_schema(
    *,
    max_items: int,
    candidate_count: int,
    description: str,
) -> dict[str, Any]:
    return {
        "type": "array",
        "items": _build_item_schema(candidate_count=candidate_count),
        "maxItems": min(max_items, candidate_count),
        "description": description,
    }


def _build_item_schema(*, candidate_count: int) -> dict[str, Any]:
    if candidate_count <= 0:
        enum_values = [0]
    else:
        enum_values = list(range(candidate_count))

    return {
        "type": "object",
        "properties": {
            "index": {
                "type": "integer",
                "enum": enum_values,
                "description": "0-based index into the original category list.",
            },
        },
        "required": ["index"],
        "additionalProperties": False,
    }


def _validate_payload(
    payload: Any,
    *,
    bundle: "NewsBundle",
) -> tuple[str, str, dict[str, list[dict[str, Any]]]]:
    if not isinstance(payload, dict):
        raise ValueError("Root JSON value must be an object.")

    overview = payload.get("overview")
    if not isinstance(overview, str):
        raise ValueError("overview must be a string.")
    # Optional: without it the digest lists the macro headlines instead.
    macro_summary = payload.get("macro_summary")
    if not isinstance(macro_summary, str):
        macro_summary = ""

    selections = {
        "macro": _validate_category_items(payload.get("macro"), bundle.macro_news, MAX_ITEMS["macro"]),
        "stock": _validate_category_items(payload.get("stock"), bundle.stock_news, MAX_ITEMS["stock"]),
        "crypto": _validate_category_items(payload.get("crypto"), bundle.crypto_news, MAX_ITEMS["crypto"]),
    }
    return overview.strip(), macro_summary.strip(), selections


def _validate_translation_payload(payload: Any, *, items: list[NewsItem]) -> list[NewsItem]:
    if not isinstance(payload, dict):
        raise ValueError("Translation JSON root must be an object.")

    if "translations" not in payload:
        raise ValueError("Translation JSON must contain a `translations` key.")

    raw_translations = payload.get("translations")
    if isinstance(raw_translations, dict):
        # Normalize dict format {"0": "title", "1": "title"} returned by some providers
        normalized: list[Any] = []
        for key, value in raw_translations.items():
            try:
                idx = int(key)
            except (ValueError, TypeError):
                raise ValueError("translations dict keys must be integer strings.")
            normalized.append({"index": idx, "title_translated": value})
        raw_translations = normalized
    if not isinstance(raw_translations, list):
        raise ValueError("translations must be a list.")

    translated_titles: dict[int, str] = {}
    for raw in raw_translations:
        if not isinstance(raw, dict):
            raise ValueError("Each translation must be an object.")
        if not {"index", "title_translated"}.issubset(raw):
            raise ValueError("Each translation must contain index and title_translated.")

        index = raw.get("index")
        if not isinstance(index, int) or isinstance(index, bool):
            raise ValueError("Each translation index must be an integer.")
        if not 0 <= index < len(items):
            raise ValueError("Translated headline index is out of bounds.")
        if index in translated_titles:
            raise ValueError("Duplicate translated headline indices are not allowed.")

        translated_title = raw.get("title_translated")
        if not isinstance(translated_title, str) or not translated_title.strip():
            raise ValueError("Each translated headline must be a non-empty string.")
        translated_titles[index] = translated_title.strip()

    missing_indices = [str(index) for index in range(len(items)) if index not in translated_titles]
    if missing_indices:
        raise ValueError(f"Missing translated headline indices: {', '.join(missing_indices)}")

    return [
        replace(item, title=_clean_translated_title(translated_titles[index], source=item.source))
        for index, item in enumerate(items)
    ]


_ECHOED_SUMMARY_RE = re.compile(r"\s*\|\s*(?:summary|zhrnutie|súhrn|popis)\s*:.*$", re.IGNORECASE | re.DOTALL)


def _clean_translated_title(title: str, *, source: str) -> str:
    """Drop a source tag or summary that a model echoed back from the prompt."""
    cleaned = _ECHOED_SUMMARY_RE.sub("", title).strip()
    tag = f"[{source}]"
    if source and cleaned.lower().startswith(tag.lower()):
        cleaned = cleaned[len(tag):].strip()
    return cleaned or title


def _validate_category_items(
    value: Any,
    source_items: list[NewsItem],
    limit: int,
) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        raise ValueError("Category output must be a list.")

    trimmed = value[:limit]
    validated: list[dict[str, Any]] = []
    seen_indices: set[int] = set()

    for raw in trimmed:
        if not isinstance(raw, dict):
            raise ValueError("Each selected item must be an object.")

        index = raw.get("index")
        if not isinstance(index, int) or isinstance(index, bool):
            raise ValueError("Each selected item index must be an integer.")
        if not 0 <= index < len(source_items):
            raise ValueError("Selected item index is out of bounds.")
        if index in seen_indices:
            raise ValueError("Duplicate indices are not allowed within a category.")

        seen_indices.add(index)
        validated.append({"index": index})

    return validated


def _copy_selected_items(
    source_items: list[NewsItem],
    selections: list[dict[str, Any]],
) -> list[NewsItem]:
    return [replace(source_items[selection["index"]]) for selection in selections]


# ---------------------------------------------------------------------------
# OpenAI providers (httpx, same format as Groq)
# ---------------------------------------------------------------------------


async def _openai_request(
    *, api_key: str, model: str, system_prompt: str, user_content: str, label: str,
    base_url: str = OPENAI_API_URL,
    image_url: str | None = None,
    json_mode: bool = True,
    response_schema: dict[str, Any] | None = None,
    reasoning_effort: str = "none",
) -> str:
    if image_url:
        user_message_content: list | str = [
            {"type": "text", "text": user_content},
            {"type": "image_url", "image_url": {"url": image_url}},
        ]
    else:
        user_message_content = user_content
    reasoning = base_url == OPENAI_API_URL and reasoning_effort != "none"
    request_json = {
        "model": model,
        "max_completion_tokens": (
            _OPENAI_REASONING_MAX_COMPLETION_TOKENS if reasoning else _OPENAI_MAX_COMPLETION_TOKENS
        ),
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_message_content},
        ],
    }

    # This helper serves both OpenAI and OpenRouter, which disagree on parameters.
    if base_url == OPENAI_API_URL:
        # GPT-5.x/6 reject any temperature but the default ("Only the default (1)
        # value is supported") and bill reasoning tokens as output. Extraction
        # and short-form rewriting default to no reasoning rather than paying
        # for tokens the task does not need; callers that form an economic
        # view opt in with OPENAI_ANALYSIS_REASONING_EFFORT.
        request_json["reasoning_effort"] = reasoning_effort
    else:
        # Gemma via OpenRouter is not a reasoning model and needs temperature
        # pinned for stable JSON.
        request_json["temperature"] = 0

    if response_schema is not None:
        # Loose json_object mode only guarantees valid JSON, not the right
        # shape: the model was free to invent its own field names for array
        # items (e.g. {"headline": ..., "source": ...} instead of {"index": N}),
        # which then failed validation and silently fell through to a weaker
        # provider. Every schema already built for Gemini's native structured
        # output is also strict-mode compatible (additionalProperties: false,
        # every property required), so the same schema constrains OpenAI here.
        request_json["response_format"] = {
            "type": "json_schema",
            "json_schema": {"name": label, "strict": True, "schema": response_schema},
        }
    elif json_mode:
        # OpenAI rejects json_object mode unless the word "json" appears in the
        # messages, so callers that want prose (captions, Slovak summaries)
        # pass json_mode=False to opt out entirely.
        request_json["response_format"] = {"type": "json_object"}

    timeout = _OPENAI_REASONING_TIMEOUT_SECONDS if reasoning else _OPENAI_TIMEOUT_SECONDS
    async with httpx.AsyncClient(timeout=timeout) as client:
        response = await client.post(
            base_url,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json=request_json,
        )
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            detail = exc.response.text.strip()
            if detail:
                raise RuntimeError(f"OpenAI {label} request failed: {detail}") from exc
            raise

    payload = response.json()
    choices = payload.get("choices") if isinstance(payload, dict) else None
    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
        if choices[0].get("finish_reason") == "length":
            # Otherwise this surfaces only as an empty or unparseable body and a
            # silent fall-through to a weaker provider.
            LOGGER.warning(
                "OpenAI %s response hit max_completion_tokens (model=%s effort=%s)",
                label,
                model,
                reasoning_effort,
            )

    return _extract_openai_compat_response_text(payload)


async def _generate_claude_digest_response(prompt: str, response_schema: dict[str, Any]) -> str:
    return await claude_client.claude_json(
        system="You are a precise financial news editor. Return only the JSON object the schema describes.",
        prompt=prompt,
        schema=response_schema,
        label="digest",
    )


async def _generate_openai_nano_digest_response(prompt: str, response_schema: dict[str, Any]) -> str:
    if not _openai_nano_api_key:
        raise RuntimeError("OpenAI Nano API key is not configured.")
    return await _openai_request(
        api_key=_openai_nano_api_key,
        model=OPENAI_NANO_MODEL,
        system_prompt="You are a precise financial news editor. Return a valid JSON object only, with no prose or markdown.",
        user_content=(
            f"{prompt}\n\n"
            "Return a JSON object with exactly these top-level keys: "
            f"{', '.join(_ROOT_KEYS)}."
        ),
        label="digest",
        response_schema=response_schema,
        reasoning_effort=OPENAI_ANALYSIS_REASONING_EFFORT,
    )


async def _generate_openai_nano_translation_response(prompt: str, response_schema: dict[str, Any]) -> str:
    if not _openai_nano_api_key:
        raise RuntimeError("OpenAI Nano API key is not configured.")
    return await _openai_request(
        api_key=_openai_nano_api_key,
        model=OPENAI_NANO_MODEL,
        system_prompt="You are a precise financial headline translator. Return a valid JSON object only, with no prose or markdown.",
        user_content=(
            f"{prompt}\n\n"
            "Return a JSON object with exactly this top-level key: "
            f"{', '.join(_TRANSLATION_ROOT_KEYS)}."
        ),
        label="translation",
        response_schema=response_schema,
    )


# ---------------------------------------------------------------------------
# OpenRouter provider (OpenAI-compatible, Gemma model)
# ---------------------------------------------------------------------------


async def _generate_openrouter_digest_response(prompt: str) -> str:
    if not _openrouter_api_key:
        raise RuntimeError("OpenRouter API key is not configured.")
    return await _openai_request(
        api_key=_openrouter_api_key,
        model=OPENROUTER_GEMMA_MODEL,
        base_url=OPENROUTER_API_URL,
        system_prompt="You are a precise financial news editor. Return a valid JSON object only, with no prose or markdown.",
        user_content=(
            f"{prompt}\n\n"
            "Return a JSON object with exactly these top-level keys: "
            f"{', '.join(_ROOT_KEYS)}."
        ),
        label="digest",
    )


async def _generate_openrouter_translation_response(prompt: str) -> str:
    if not _openrouter_api_key:
        raise RuntimeError("OpenRouter API key is not configured.")
    return await _openai_request(
        api_key=_openrouter_api_key,
        model=OPENROUTER_GEMMA_MODEL,
        base_url=OPENROUTER_API_URL,
        system_prompt="You are a precise financial headline translator. Return a valid JSON object only, with no prose or markdown.",
        user_content=(
            f"{prompt}\n\n"
            "Return a JSON object with exactly this top-level key: "
            f"{', '.join(_TRANSLATION_ROOT_KEYS)}."
        ),
        label="translation",
    )


def _vision_capable_providers() -> list[tuple[str, str, str]]:
    """Return (label, api_key, base_url) providers for image-aware calls, in priority order.

    OpenAI first: its vision is confirmed working and, unlike the free Gemma
    model, it is not subject to upstream per-day rate limits that used to make
    meme evaluation fail silently for a whole day.
    """
    providers: list[tuple[str, str, str]] = []
    if _openai_nano_api_key:
        providers.append(("OpenAI", _openai_nano_api_key, OPENAI_API_URL))
    if _openrouter_api_key:
        providers.append(("OpenRouter", _openrouter_api_key, OPENROUTER_API_URL))
    return providers


def _model_for(base_url: str) -> str:
    return OPENAI_MODEL if base_url == OPENAI_API_URL else OPENROUTER_GEMMA_MODEL


async def evaluate_meme(post_title: str, flair: str | None = None, image_url: str | None = None) -> bool:
    """Ask the model whether a Reddit post is a meme (not news/chart/screenshot).

    Returns True if the post is a meme, False if it appears to be news or a chart.
    Falls back to True (assume meme) when no provider is configured so the bot
    still posts rather than silently dropping everything.
    """
    providers = _vision_capable_providers()
    if not providers:
        return True  # no key: skip eval, assume it's a meme

    flair_hint = f" (flair: {flair})" if flair else ""
    user_content = (
        f'Reddit r/wallstreetbets post title: "{post_title}"{flair_hint}\n\n'
        "Is this a GENUINELY FUNNY MEME IMAGE — a purpose-made joke, humorous illustration, "
        "or comedic image format (like a meme template, cartoon, or funny photoshop)?\n\n"
        "Reply NO if the post is any of the following:\n"
        "- A screenshot of a tweet, X/Twitter post, or other social media post\n"
        "- A screenshot of a news article, financial headline, or Bloomberg/Reuters clip\n"
        "- A screenshot of a brokerage app (Robinhood, Webull, TD Ameritrade, portfolio gains/losses, positions)\n"
        "- A screenshot of a Reddit comment, Reddit thread, or Reddit post\n"
        "- A chart, graph, candlestick chart, or technical analysis image\n"
        "- A stock ticker or price feed screenshot\n"
        "- A photo of a real person or real-world scene without a clear joke\n"
        "- Anything that is primarily a screenshot of real content rather than a crafted meme\n\n"
        "Reply YES only if it is clearly a purpose-made funny meme, joke image, or humorous illustration.\n"
        "When in doubt, reply NO."
    )
    for provider_label, api_key, base_url in providers:
        try:
            raw = await _openai_request(
                api_key=api_key,
                model=_model_for(base_url),
                base_url=base_url,
                system_prompt=(
                    "You are a strict meme quality filter for a Discord bot. "
                    "Decide whether a Reddit post contains a genuinely funny meme — not a screenshot, chart, or news. "
                    "Reply with only YES or NO."
                ),
                user_content=user_content,
                label="meme_eval",
                image_url=image_url,
                json_mode=False,
            )
            return raw.strip().upper().startswith("YES")
        except Exception:
            LOGGER.warning(
                "Meme evaluation via %s failed, trying next provider", provider_label, exc_info=True
            )

    LOGGER.warning("Meme evaluation failed on every provider, defaulting to True")
    return True


async def generate_meme_caption(post_title: str) -> str | None:
    """Generate a short witty Discord caption for a WSB meme.

    Returns None when no provider is configured; the caller should fall back to the raw title.
    """
    providers = _vision_capable_providers()
    if not providers:
        return None

    user_content = (
        f'Reddit r/wallstreetbets meme title: "{post_title}"\n\n'
        "Write a short witty comment (5-15 words) to post alongside this financial meme in Discord. "
        "Keep it punchy, lowercase, casual — like a trader's reaction. "
        'Examples: "i\'m sorry bears.", "the market remembers.", "this is fine.", "we are so back." '
        "Return only the comment, no quotes, no explanation."
    )
    for provider_label, api_key, base_url in providers:
        try:
            raw = await _openai_request(
                api_key=api_key,
                model=_model_for(base_url),
                base_url=base_url,
                system_prompt="You write short, punchy captions for financial memes shared in Discord.",
                user_content=user_content,
                label="meme_caption",
                json_mode=False,
            )
            caption = raw.strip().strip('"').strip("'")
            if caption:
                return caption
        except Exception:
            LOGGER.warning(
                "Meme caption via %s failed, trying next provider", provider_label, exc_info=True
            )

    LOGGER.warning("Meme caption generation failed on every provider")
    return None


async def evaluate_f1_topic(
    post_title: str,
    flair: str | None,
    selftext: str,
    score: int,
    age_hours: float,
) -> bool:
    """Binary filter: True if the r/formula1 post is worth posting to Discord.

    Uses OpenAI Nano (paid, generous quotas). The previous OpenRouter free Gemma
    model hit per-day rate limits and silently dropped every F1 post; Nano has plenty
    of headroom and is the same model the F1 RSS news pipeline already uses.

    Defaults to True on failure — we'd rather post a borderline call than drop a
    real breaking story because the gate threw a transient error. Reject criteria
    are deliberately narrow (only obvious shitposting/memes), so most r/formula1
    hot posts pass.
    """
    if not _openai_nano_api_key:
        return True

    # Reddit's RSS feed does not expose score or flair, so they arrive here as 0/None
    # for every post. Pasting "skore: 0" into the prompt would mislead the model into
    # reading a viral post as unpopular. Only include each line when the signal is real.
    lines = [f'titulok: "{post_title}"']
    if flair:
        lines.append(f"flair: {flair}")
    if score > 0:
        lines.append(f"skore: {score}")
    lines.append(f"vek: {age_hours:.0f} hodin")
    text_preview = selftext[:500] if selftext else "(link/foto post, bez textu)"
    lines.append(f"text: {text_preview}")
    user_content = (
        "\n".join(lines)
        + "\n\nje toto post z r/formula1 ktory stoji za to zdielat na discorde?\n"
        "ano = vysledky pretekov/kvalifikacie/trenov, paddock drama, prestupy, FIA "
        "rozhodnutia, technicke zmeny auta, oznamenia tymov, fotky/videa aut alebo "
        "zo zakulisia, breaking news, vtipne klipy z pretekov, zaujimave momenty, "
        "diskusie o aktualnych pretekoch, otazky na komunitu o aktualnom dianí.\n"
        "nie = ciste fan art bez kontextu, opinion piece bez novej informacie, "
        "memy bez akejkolvek hodnoty, off-topic posty (F2/IndyCar bez napojenia na F1).\n"
        "ked si na vahach, vrat true — sort=hot na reddite uz odfiltroval slabe posty.\n"
        'vrat json: {"relevant": true} alebo {"relevant": false}'
    )
    try:
        raw = await _openai_request(
            api_key=_openai_nano_api_key,
            model=OPENAI_NANO_MODEL,
            system_prompt=(
                "si filter pre f1 reddit posty. odpovedz iba validnym json objektom s "
                'jednym klucom "relevant" (true/false). bud permisivny — sort=hot uz '
                "odfiltroval slabe posty, takze vacsina by mala prejst."
            ),
            user_content=user_content,
            label="f1_eval",
        )
        data = json.loads(raw)
        if isinstance(data, dict) and isinstance(data.get("relevant"), bool):
            verdict = data["relevant"]
        else:
            verdict = True
        LOGGER.info(
            "f1_eval verdict=%s raw=%r title=%r", verdict, raw.strip()[:60], post_title[:80]
        )
        return verdict
    except Exception:
        LOGGER.warning("F1 topic evaluation failed, defaulting to True (keeping post)", exc_info=True)
        return True


async def summarize_f1_post_sk(
    post_title: str,
    selftext: str,
    flair: str | None,
) -> str:
    """Generate a 2-3 sentence Slovak summary in a plain, dry voice (no em dashes).

    Uses OpenAI Nano for the same rate-limit reasons as evaluate_f1_topic.
    Returns the original title on failure so the embed always has a description.
    """
    if not _openai_nano_api_key:
        return post_title

    flair_hint = f" [{flair}]" if flair else ""
    text_preview = selftext[:800] if selftext else ""
    user_content = (
        f'titulok: "{post_title}"{flair_hint}\n'
        + (f"text: {text_preview}\n" if text_preview else "")
        + "\nnapis 2-3 kratke vety v slovencine. "
        "zhrn o co ide. bez zbytocnych slov, bez em pomlciek, bez metafor, "
        "bez uvodzovacich fraz ako 'v skratke' alebo 'teda'. "
        "ak nie je k dispozicii text (len odkaz), zhrn podla titulku a flairov "
        "a na konci pridam 'detail v odkaze nizssie' prirodzene. "
        "max 280 znakov celkovo."
    )
    try:
        raw = await _openai_request(
            api_key=_openai_nano_api_key,
            model=OPENAI_NANO_MODEL,
            system_prompt=(
                "si novinarski asistent pre f1. pises kratke, vecne zhrnutia v slovencine. "
                "bez em pomlciek, bez metafor, bez zbytocnych slov."
            ),
            user_content=user_content,
            label="f1_summary",
            json_mode=False,
        )
        summary = raw.strip().strip('"').strip("'")
        return summary[:280] if summary else post_title
    except Exception:
        LOGGER.warning("F1 summary generation failed", exc_info=True)
        return post_title


async def evaluate_f1_news_item(title: str, summary: str) -> bool:
    """Binary filter: True if the RSS item is relevant F1 news worth posting.

    Uses nano. Defaults to True on failure — we prefer false positives to
    dropping real breaking news. Returns False if nano says the item is
    memes / fan content / off-topic / opinion-without-news.
    """
    if not _openai_nano_api_key:
        return True
    preview = (summary or "").strip()
    if len(preview) > 400:
        preview = preview[:400] + "..."
    user_content = (
        f'titulok: "{title}"\n'
        f"zhrnutie: {preview or '(bez textu)'}\n\n"
        "je toto relevantna f1 spravu?\n"
        "ano = vysledky pretekov/kvalifikacie/trenov, paddock news, prestupy jazdcov, "
        "technicke zmeny, FIA rozhodnutia, grid penalty, havarie, motorove/prevodovkove "
        "vymeny, oznamenia tymov.\n"
        "nie = memy, opinion piece bez novej informacie, historicke spominania, clankov "
        "o inych serie (WEC, IndyCar, F2 ak nie je spojene s F1), fantasy/betting tipy.\n"
        'vrat json: {"relevant": true} alebo {"relevant": false}'
    )
    try:
        raw = await _openai_request(
            api_key=_openai_nano_api_key,
            model=OPENAI_NANO_MODEL,
            system_prompt=(
                "si filter pre f1 spravy. odpovedz iba validnym json objektom s jednym "
                'klucom "relevant" (true/false).'
            ),
            user_content=user_content,
            label="f1_news_filter",
        )
        data = json.loads(raw)
        if isinstance(data, dict) and isinstance(data.get("relevant"), bool):
            return data["relevant"]
        return True
    except Exception:
        LOGGER.warning("F1 news filter failed, keeping item", exc_info=True)
        return True


async def summarize_f1_news_sk(items: list[NewsItem]) -> list[NewsItem]:
    """Generate concise 1-sentence Slovak summaries of F1 news items.

    Uses both the RSS title and description to produce a factual summary
    of what the article actually says, cutting clickbait framing.
    Falls back to the original title on failure.
    """
    copied = [replace(item) for item in items]
    if not copied or not _openai_nano_api_key:
        return copied

    parts = []
    for i, it in enumerate(copied):
        rss_desc = (it.summary or "").strip()[:300]
        if rss_desc:
            parts.append(f"{i}. [{it.source}] {it.title}\nPopis: {rss_desc}")
        else:
            parts.append(f"{i}. [{it.source}] {it.title}")

    user_content = (
        "Pre každú F1 správu napíš 1 vetu v slovenčine (max 120 znakov) "
        "ktorá hovorí ČO sa stalo — priamy fakt, nie clickbait tituľok.\n"
        "Pravidlá:\n"
        "- zachovaj mená (Verstappen, Red Bull, Ferrari, FIA...)\n"
        "- qualifying -> kvalifikácia, engine -> motor, grid penalty -> penalizácia, "
        "pit stop -> zastávka, DNF -> nedokončil, gearbox -> prevodovka\n"
        "- žiadne uvodzovky okolo výsledku, žiadne em-pomlčky\n"
        "- ak nie je popis, zhrň podľa tituľku\n"
        'Vrát JSON: {"summaries": [{"index": 0, "text": "..."}, ...]}\n\n'
        "Správy:\n" + "\n\n".join(parts)
    )
    try:
        raw = await _openai_request(
            api_key=_openai_nano_api_key,
            model=OPENAI_NANO_MODEL,
            system_prompt=(
                "si slovenský F1 novinár. pre každú správu napíš jednu vecnú vetu čo sa stalo. "
                "vráť iba JSON objekt s kľúčom 'summaries'."
            ),
            user_content=user_content,
            label="f1_summarize",
        )
        data = json.loads(raw)
    except Exception:
        LOGGER.warning("F1 news summarization failed, keeping originals", exc_info=True)
        return copied

    summaries = data.get("summaries") if isinstance(data, dict) else None
    if not isinstance(summaries, list):
        return copied

    mapping: dict[int, str] = {}
    for entry in summaries:
        if not isinstance(entry, dict):
            continue
        try:
            idx = int(entry.get("index"))
        except (TypeError, ValueError):
            continue
        text = entry.get("text")
        if isinstance(text, str) and text.strip():
            mapping[idx] = text.strip()

    for idx, item in enumerate(copied):
        summarized = mapping.get(idx)
        if summarized:
            item.title = summarized
    return copied


def _extract_ollama_response_text(payload: Any) -> str:
    if not isinstance(payload, dict):
        raise ValueError("Ollama returned an invalid response payload.")

    message = payload.get("message")
    if not isinstance(message, dict):
        raise ValueError("Ollama returned no message.")

    content = message.get("content")
    if isinstance(content, str) and content.strip():
        return content

    raise ValueError("Ollama returned an empty response body.")


def _extract_openai_compat_response_text(payload: Any) -> str:
    choices = payload.get("choices") if isinstance(payload, dict) else None
    if not isinstance(choices, list) or not choices:
        raise ValueError("API returned no choices.")

    message = choices[0].get("message", {}) if isinstance(choices[0], dict) else {}
    content = message.get("content")
    if isinstance(content, str) and content.strip():
        return content

    if isinstance(content, list):
        joined = "".join(
            part.get("text", "")
            for part in content
            if isinstance(part, dict) and part.get("type") == "text"
        ).strip()
        if joined:
            return joined

    raise ValueError("API returned an empty response body.")


